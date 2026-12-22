"""The merge train (MRG-3): every rule, on a local bare remote with a stub CI.

Each test builds its own bare repository, its own seed clone and its own stub CI
command inside the framework's temporary directory; `git init` happens only
there. The train never contacts a code host, never pushes to an integration
branch and never merges in this step, so every case below lands on a local
remote or not at all.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

# The fixtures make hundreds of git calls. On a workstation whose `git` on PATH
# is a guarded wrapper (a PowerShell start per call) that is minutes per test;
# prefer a real binary where one is installed. A runner with plain git is
# unaffected.
for _dir in ("C:/Program Files/Git/cmd", "C:/Program Files/Git/bin"):
    if Path(_dir, "git.exe").is_file():
        os.environ["PATH"] = _dir + os.pathsep + os.environ.get("PATH", "")
        break

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import merge_train as mt  # noqa: E402

BASE_REF = "integration/s1"

# The fixture derived file: counts.txt is generated from inputs/*.txt.
COUNT_PY = '''\
import pathlib

root = pathlib.Path("inputs")
lines = ["%s:%d" % (path.name, len(path.read_text(encoding="utf-8").strip()))
         for path in sorted(root.glob("*.txt"))]
pathlib.Path("counts.txt").write_text("\\n".join(lines) + "\\n", encoding="utf-8",
                                     newline="\\n")
'''

# The stub CI: a PR may add ci_extra.py, which then decides its own result.
CI_PY = '''\
import os
import subprocess
import sys

if os.path.exists("ci_extra.py"):
    sys.exit(subprocess.run([sys.executable, "ci_extra.py"]).returncode)
sys.exit(0)
'''

RUN_TESTS_PY = '''\
"""Run the tests folder when the tree has one; a tree without it is green."""
import pathlib
import sys
import unittest

if not pathlib.Path("tests").is_dir():
    sys.exit(0)
result = unittest.TextTestRunner(verbosity=0).run(
    unittest.defaultTestLoader.discover("tests"))
sys.exit(0 if result.wasSuccessful() else 1)
'''

BASE_REF_HELPER = '''\
import subprocess

BASE_REF = "refs/remotes/origin/integration/s1"


def read_base(path):
    out = subprocess.run(["git", "show", "%s:%s" % (BASE_REF, path)],
                         capture_output=True, text=True)
    return out.stdout if out.returncode == 0 else None
'''


class Fixture:
    """A bare remote, a seed clone and the helper operations the cases share."""

    def __init__(self, case, derived=True, base_files=None):
        self.root = Path(tempfile.mkdtemp(prefix="merge-train-"))
        case.addCleanup(shutil.rmtree, str(self.root), True)
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self.git_ok("init", "--quiet", "--bare", "-b", "main", str(self.remote),
                    cwd=self.root)
        self.git_ok("clone", "--quiet", str(self.remote), str(self.seed), cwd=self.root)
        files = {"README.md": "merge-train fixture\n",
                 "inputs/base.txt": "base\n",
                 "ci.py": CI_PY,
                 "tools/count.py": COUNT_PY}
        if derived:
            files["derived.json"] = json.dumps(
                {"derived": [{"path": "counts.txt",
                              "command": [sys.executable, "tools/count.py"]}]},
                indent=2) + "\n"
        files.update(base_files or {})
        for path, text in files.items():
            self.write(path, text)
        self.git_ok("add", "-A", ".")
        self.git_ok("commit", "--quiet", "-m", "fixture base")
        if derived:
            subprocess.run([sys.executable, "tools/count.py"], cwd=str(self.seed),
                           check=True)
            self.git_ok("add", "counts.txt")
            self.git_ok("commit", "--quiet", "-m", "fixture: counts")
        self.git_ok("push", "--quiet", "origin", "HEAD:main")
        self.git_ok("checkout", "--quiet", "-b", BASE_REF)
        self.git_ok("push", "--quiet", "origin", BASE_REF)

    # -- git -----------------------------------------------------------

    def git(self, *args, cwd=None, git_dir=None):
        command = ["git"]
        if git_dir:
            command += ["--git-dir", str(git_dir)]
        command += ["-c", "core.autocrlf=false", "-c", "user.name=fixture",
                    "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false"]
        return subprocess.run(command + [str(arg) for arg in args],
                              cwd=str(cwd or self.seed), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")

    def git_ok(self, *args, cwd=None, git_dir=None):
        proc = self.git(*args, cwd=cwd, git_dir=git_dir)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(str(a) for a in args)} failed: "
                                 f"{proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def write(self, rel, text):
        path = self.seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    # -- branches ------------------------------------------------------

    def head(self, ref):
        out = self.git("rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}",
                       git_dir=self.remote)
        if out.returncode != 0:
            raise AssertionError(f"no head for {ref}: {out.stderr}")
        return out.stdout.strip()

    def tree(self, ref):
        return self.git_ok("rev-parse", "--verify", f"{ref}^{{tree}}",
                           git_dir=self.remote).strip()

    def parent(self, sha):
        return self.git_ok("rev-parse", f"{sha}^", git_dir=self.remote).strip()

    def is_ancestor(self, maybe, rev):
        return self.git("merge-base", "--is-ancestor", maybe, rev,
                        git_dir=self.remote).returncode == 0

    def branch(self, name, files=None, remove=(), base=None, commit_derived=False):
        base = base or BASE_REF
        self.git_ok("checkout", "--quiet", "-B", name, base)
        self.git_ok("reset", "--quiet", "--hard", base)
        self.git_ok("clean", "--quiet", "-ffd")
        for rel in remove:
            (self.seed / rel).unlink()
        for rel, text in (files or {}).items():
            self.write(rel, text)
        if commit_derived:
            subprocess.run([sys.executable, "tools/count.py"], cwd=str(self.seed),
                           check=True)
        self.git_ok("add", "-A", ".")
        self.git_ok("commit", "--quiet", "-m", f"{name}: change")
        self.git_ok("push", "--quiet", "--force", "origin", name)
        return self.head(name)

    def move_base(self, sha):
        self.git_ok("update-ref", f"refs/heads/{BASE_REF}", sha, git_dir=self.remote)

    def bring_up_to_date(self, ref, head):
        """The lane's own update: merge the base in, keep its derived file."""
        self.git_ok("checkout", "--quiet", ref)
        self.git_ok("reset", "--quiet", "--hard")
        self.git_ok("clean", "--quiet", "-ffd")
        merged = self.git("merge", "--no-ff", "--no-commit", head)
        if merged.returncode not in (0, 1):
            raise AssertionError(f"git merge failed: {merged.stderr}")
        if not self.git("diff", "--name-only", "--diff-filter=U").stdout:
            raise AssertionError(
                f"the fixture expects a conflict in the derived file (ref {ref}, "
                f"merge of {head[:12]} returned {merged.returncode})")
        self.git_ok("checkout", "--ours", "--", "counts.txt")
        self.git_ok("add", "-A", ".")
        self.git_ok("commit", "--quiet", "--no-edit")
        self.git_ok("push", "--quiet", "origin", ref)

    def show(self, rev, path):
        out = self.git("show", f"{rev}:{path}", git_dir=self.remote)
        return out.stdout if out.returncode == 0 else None

    def regenerate_at(self, rev):
        """counts.txt as the derived command produces it on `rev`."""
        work = Path(tempfile.mkdtemp(dir=str(self.root)))
        shutil.rmtree(work)
        self.git_ok("clone", "--quiet", str(self.remote), str(work), cwd=self.root)
        self.git_ok("checkout", "--quiet", "--detach", rev, cwd=work)
        subprocess.run([sys.executable, "tools/count.py"], cwd=str(work), check=True)
        return (work / "counts.txt").read_text(encoding="utf-8")


class HookRunner:
    """A runner that can act while a composed run is in flight."""

    def __init__(self, inner, hook):
        self.inner = inner
        self.hook = hook
        self.calls = inner.calls

    def run(self, sha, **kwargs):
        state = self.inner.run(sha, **kwargs)
        if kwargs.get("label") != "entry":
            self.hook(state)
        return state


class GhostRunner:
    """Reports a run id the host does not hold: a union without its own run."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = inner.calls

    def run(self, sha, **kwargs):
        self.inner.run(sha, **kwargs)
        return mt.RunState("run-ghost", sha, mt.GREEN)


class OtherHeadRunner:
    """Reports success for a different commit than the composed one."""

    def __init__(self, inner, other_sha):
        self.inner = inner
        self.other_sha = other_sha
        self.calls = inner.calls

    def run(self, sha, **kwargs):
        state = self.inner.run(sha, **kwargs)
        return mt.RunState(state.run_id, self.other_sha, mt.GREEN)


class StatusRunner:
    """Writes a status of its choosing into the host's own run record."""

    def __init__(self, inner, runs_dir, status):
        self.inner = inner
        self.runs_dir = Path(runs_dir)
        self.status = status
        self.calls = inner.calls

    def run(self, sha, **kwargs):
        state = self.inner.run(sha, **kwargs)
        path = self.runs_dir / f"{state.run_id}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["status"] = self.status
        path.write_text(json.dumps(doc), encoding="utf-8")
        return mt.RunState(state.run_id, sha, self.status)


class MoveOnMergeHost(mt.LocalGitHost):
    """A host that finds the base moved when the train calls merge."""

    def __init__(self, *args, move_to=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.move_to = move_to

    def merge(self, number, *, expected_head, expected_base, message):
        if self.move_to:
            self.git_ok_move(self.move_to)
        return super().merge(number, expected_head=expected_head,
                             expected_base=expected_base, message=message)

    def git_ok_move(self, sha):
        subprocess.run(["git", "--git-dir", str(self.remote), "update-ref",
                        f"refs/heads/{self.base_ref}", sha], check=True,
                       capture_output=True)


class LandedElsewhereHost(mt.LocalGitHost):
    """A host that cannot refuse a moved base: it lands another tree."""

    def __init__(self, *args, land_at=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.land_at = land_at

    def merge(self, number, *, expected_head, expected_base, message):
        subprocess.run(["git", "--git-dir", str(self.remote), "update-ref",
                        f"refs/heads/{self.base_ref}", self.land_at], check=True,
                       capture_output=True)
        self.merges.append({"pr": number, "head": self.land_at,
                            "base": expected_base, "message": message})
        return self.land_at


class TrainCase(unittest.TestCase):
    def fixture(self, **kwargs):
        return Fixture(self, **kwargs)

    def setup(self, fx):
        self.runs = fx.root / "runs"
        self.runner = mt.LocalRunHost(fx.remote, self.runs,
                                      [sys.executable, "ci.py"], base_ref=BASE_REF)
        self.host = mt.LocalGitHost(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        self.repo = mt.ScratchRepo(fx.remote, fx.root / "scratch")
        self.lease = mt.RemoteWriteLease()
        return self.host, self.runner, self.repo

    def train(self, fx, *, land=True, clock=time.time, host=None, runner=None,
              lease="default"):
        host = host if host is not None else self.host
        runner = runner if runner is not None else self.runner
        if lease == "default":
            lease = self.lease if land else None
        return mt.MergeTrain(host, runner, self.repo, BASE_REF, land=land,
                             lease=lease, clock=clock)

    def entry(self, fx, ref, base_sha=None):
        base_sha = base_sha or fx.head(BASE_REF)
        state = self.runner.run(fx.head(ref), base_ref=BASE_REF, base_sha=base_sha,
                                label="entry")
        return state.run_id

    def derived_prs(self, fx, numbers=(1, 2, 3, 4), commit_derived=False):
        out = []
        for number in numbers:
            head = fx.branch(f"pr/{number}", {f"inputs/p{number}.txt":
                                              f"input {number}\n"},
                             commit_derived=commit_derived)
            out.append({"number": number, "ref": f"pr/{number}", "head": head})
        return out

    def queue(self, fx, prs, **extra):
        entries = []
        for pr in prs:
            options = dict(extra.get(pr["number"], {}))
            if "entry_run" not in options:
                options["entry_run"] = self.entry(fx, pr["ref"])
            entries.append(mt.QueueEntry(pr["number"], pr["ref"], **options))
        return entries

    def batch(self, report):
        self.assertEqual(len(report["batches"]), 1, report)
        return report["batches"][0]

    def composed_calls(self):
        return [call for call in self.runner.calls if call["label"] != "entry"]


class TreadmillTest(TrainCase):
    """Rules 2, 3, 4, 5: the composed tree is the tested tree, once."""

    def test_treadmill_replay(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx)
        entries = self.queue(fx, prs)
        entry_ids = [call["run_id"] for call in runner.calls]
        train = self.train(fx)
        report = train.run(lambda: entries)

        self.assertIsNone(report["refused"], report)
        batch = self.batch(report)
        self.assertTrue(batch["landed"])
        # one composed run for four PRs; no own-head run repeated
        self.assertEqual(len(self.composed_calls()), 1, runner.calls)
        self.assertEqual([call["run_id"] for call in runner.calls
                          if call["label"] == "entry"], entry_ids)
        # no lane re-push and no lane branch touched by the train
        self.assertTrue(all(push["ref"].startswith("train/") for push in train.pushes))
        for pr in prs:
            self.assertEqual(fx.head(pr["ref"]), pr["head"])
        # every change landed, and the derived file equals its regeneration
        landed = fx.head(BASE_REF)
        for pr in prs:
            self.assertIsNotNone(fx.show(landed, f"inputs/p{pr['number']}.txt"))
        self.assertEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))
        self.assertIsNotNone(batch["regeneration_commit"])
        self.assertEqual(batch["composed_tree"], fx.tree(landed))

    def test_derived_file_equals_its_regeneration(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        landed = fx.head(BASE_REF)
        self.assertEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))
        regeneration = batch["regeneration_commit"]
        self.assertTrue(regeneration)
        self.assertEqual(fx.parent(regeneration), batch["merges"][-1]["merge"])

    def test_the_batch_record_names_prs_tree_and_run(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3))
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual(sorted(row["number"] for row in batch["prs"]), [1, 2, 3])
        for pr, row in zip(prs, batch["prs"]):
            self.assertEqual(row["head_sha"], pr["head"])
            self.assertEqual(row["entry_run"], entries[pr["number"] - 1].entry_run)
        self.assertEqual(sorted(merge["number"] for merge in batch["merges"]), [1, 2, 3])
        self.assertEqual(batch["run"]["sha"], batch["composed_sha"])
        self.assertEqual(batch["run"]["status"], mt.GREEN)
        self.assertEqual(batch["readback"]["tree"], batch["composed_tree"])
        self.assertTrue(batch["intent"].startswith("bvh:merge-"))

    def test_order_follows_dependencies_then_ready_time(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", ready_at=5, entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", ready_at=1, entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", depends_on=(1,),
                          entry_run=self.entry(fx, "pr/3", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2, 1, 3])

    def test_an_unmet_dependency_is_not_composed(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", depends_on=(99,),
                          entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual(batch["merges"][0]["number"], 1)
        self.assertEqual(len(batch["merges"]), 1)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("dependency 99", row["decision"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p2.txt"))

    def test_a_lane_repush_invalidates_its_entry_run(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        run_id = self.entry(fx, "pr/1")
        # the lane pushes again; the entry ticket is for the old head
        fx.branch("pr/1", {"inputs/p1.txt": "input 1 again\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=run_id)]
        report = self.train(fx).run(lambda: entries)
        self.assertEqual(report["batches"], [])
        row = report["idle"][0]["prs"][0]
        self.assertIn("another head", row["decision"])
        self.assertEqual(report["landed"], [])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))


class TwoBatchTest(TrainCase):
    """R17: one held PR and one arrival; two composed runs, no re-push."""

    def test_two_batches_held_pr_and_arrival(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3, 4))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", entry_run=self.entry(fx, "pr/3", base)),
            mt.QueueEntry(4, "pr/4", ready_at=50, entry_run=self.entry(fx, "pr/4", base)),
        ]
        clock = {"now": 0}
        arrived = []

        def on_composed(state):
            if arrived:
                return
            arrived.append(True)
            head = fx.branch("pr/5", {"inputs/p5.txt": "input 5\n"})
            entries.append(mt.QueueEntry(
                5, "pr/5", entry_run=self.entry(fx, "pr/5", fx.head(BASE_REF))))
            self.assertEqual(fx.head("pr/5"), head)
            clock["now"] = 100

        hook = HookRunner(runner, on_composed)
        report = self.train(fx, runner=hook, clock=lambda: clock["now"]).run(
            lambda: entries)

        self.assertIsNone(report["refused"], report)
        self.assertEqual(len(report["batches"]), 2, report)
        first, second = report["batches"]
        self.assertEqual([merge["number"] for merge in first["merges"]], [1, 2, 3])
        self.assertEqual(sorted(merge["number"] for merge in second["merges"]),
                         [4, 5])
        held = [row for row in first["prs"] if row["number"] == 4][0]
        self.assertEqual(held["decision"], "held: not ready")
        # two composed runs, five entry runs, none of them repeated
        self.assertEqual(len(self.composed_calls()), 2, runner.calls)
        self.assertEqual(len([call for call in runner.calls
                              if call["label"] == "entry"]), 5)
        # the held PR kept its own-head run and was not re-pushed
        held_row = [row for row in second["prs"] if row["number"] == 4][0]
        self.assertEqual(held_row["entry_run"], entries[3].entry_run)
        self.assertEqual(fx.head("pr/4"), prs[3]["head"])
        self.assertTrue(all(push["ref"].startswith("train/") for push in report["pushes"]))
        landed = fx.head(BASE_REF)
        for number in (1, 2, 3, 4, 5):
            self.assertIsNotNone(fx.show(landed, f"inputs/p{number}.txt"))
        self.assertEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))
        self.assertEqual([sorted(numbers) for numbers in report["landed"]],
                         [[1, 2, 3], [4, 5]])

    def test_control_arm_two_batches_counts_pushes_and_runs(self):
        """The source project's rule on the same fixture: stale PRs, pushes, runs."""
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3, 4), commit_derived=True)
        entry_runs = len(runner.calls)
        pushes = 0
        stale_per_phase = []

        def stale_now():
            """PRs neither merged into the base nor containing it: the old rule's cost."""
            head = fx.head(BASE_REF)
            out = []
            for pr in prs[1:]:
                tip = fx.head(pr["ref"])
                if not fx.is_ancestor(head, tip) and not fx.is_ancestor(tip, head):
                    out.append(pr["number"])
            return out

        # the first merge; from here every open PR is stale until it is updated
        fx.move_base(fx.head("pr/1"))
        stale_per_phase.append(stale_now())
        for pr in prs[1:]:
            # the rule: a PR merges only when it is up to date, so every
            # remaining PR is brought up to date and re-run before the next merge
            for other in list(prs[1:]):
                if other["number"] in stale_now():
                    head = fx.head(BASE_REF)
                    fx.bring_up_to_date(other["ref"], head)
                    pushes += 1
                    runner.run(fx.head(other["ref"]), base_ref=BASE_REF, base_sha=head,
                               label="entry")
            fx.move_base(fx.head(pr["ref"]))
            stale_per_phase.append(stale_now())
        own_runs = len(runner.calls) - entry_runs
        self.assertEqual(stale_per_phase, [[2, 3, 4], [3, 4], [4], []])
        self.assertEqual(pushes, 6)
        self.assertEqual(own_runs, 6)
        landed = fx.head(BASE_REF)
        # every lane committed its own derived file and the hand merge kept one side
        self.assertNotEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))


class UnionTest(TrainCase):
    """A union without its own run is not merged; its red twin merges nothing."""

    def test_union_without_a_run_is_not_merged(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        entries = self.queue(fx, prs)
        report = self.train(fx, runner=GhostRunner(runner)).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("cannot be read", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(host.merges, [])

    def test_union_red_twin_merges_nothing(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"feature.txt": "feature\n"})
        fx.branch("pr/2", {"ci_extra.py": (
            "import os\nimport sys\n"
            "if os.path.exists('feature.txt'):\n"
            "    print('feature.txt is present: red on purpose')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n")})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        red = [attempt for attempt in batch["attempts"]
               if attempt["status"] == mt.RED]
        self.assertTrue(red, batch["attempts"])
        # the union itself was never merged
        self.assertEqual([merge["head"] for merge in host.merges],
                         [attempt["composed_sha"] for attempt in batch["attempts"][-1:]])
        self.assertNotIn(red[0]["composed_sha"], [merge["head"] for merge in host.merges])
        # and the later PR was ejected, the first one landed
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "feature.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "ci_extra.py"))


class EjectTest(TrainCase):
    """Rule 6: eject the first red PR with its log, re-compose the rest."""

    def test_third_pr_ejected_and_the_rest_land(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3, 4))
        # PR 3 is green alone and red with PR 2's marker
        fx.branch("pr/2", {"inputs/p2.txt": "input 2\n", "p2_marker.txt": "2\n"})
        fx.branch("pr/3", {"inputs/p3.txt": "input 3\n", "ci_extra.py": (
            "import os\nimport sys\n"
            "if os.path.exists('p2_marker.txt'):\n"
            "    print('p2_marker.txt is present: red on purpose')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n")})
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual(len(self.composed_calls()), 4, runner.calls)
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [3])
        self.assertTrue(batch["ejects"][0]["log"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1, 2, 4])
        self.assertTrue(batch["landed"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "ci_extra.py"))
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"),
                         fx.regenerate_at(fx.head(BASE_REF)))

    def test_a_conflicting_pr_is_left_out_without_a_run(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"inputs/p1.txt": "a different p1\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("conflict", row["decision"])
        self.assertEqual(len(self.composed_calls()), 1, runner.calls)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertEqual(fx.show(fx.head(BASE_REF), "inputs/p1.txt"), "input 1\n")

    def test_dependent_of_the_ejected_pr_is_ejected(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2, 3, 4))
        fx.branch("pr/2", {"inputs/p2.txt": "input 2\n", "p2_marker.txt": "2\n"})
        fx.branch("pr/3", {"inputs/p3.txt": "input 3\n", "ci_extra.py": (
            "import os\nimport sys\n"
            "if os.path.exists('p2_marker.txt'):\n"
            "    print('p2_marker.txt is present: red on purpose')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n")})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", entry_run=self.entry(fx, "pr/3", base)),
            mt.QueueEntry(4, "pr/4", depends_on=(3,),
                          entry_run=self.entry(fx, "pr/4", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual(sorted(entry["number"] for entry in batch["ejects"]), [3, 4])
        dependent = [entry for entry in batch["ejects"] if entry["number"] == 4][0]
        self.assertIn("depends on the ejected PR 3", dependent["reason"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p4.txt"))

    def test_assertion_pr_lands_when_the_breaker_is_ejected(self):
        fx = self.fixture(base_files={"value.txt": "5\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tests/test_value.py": (
            "import pathlib\nimport unittest\n\n\n"
            "class ValueTest(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(\n"
            "            pathlib.Path('value.txt').read_text().strip(), '5')\n"),
            "ci_extra.py": RUN_TESTS_PY})
        fx.branch("pr/2", {"value.txt": "7\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        # the PR that adds the assertion runs the tests folder itself, so a tree
        # without that folder is green and the assertion is real where it exists
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "tests/test_value.py"))
        self.assertEqual(fx.show(fx.head(BASE_REF), "value.txt"), "5\n")

    def test_assertion_pr_ejected_names_its_test_change(self):
        fx = self.fixture(base_files={"value.txt": "5\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tests/test_value.py": (
            "import pathlib\nimport unittest\n\n\n"
            "class ValueTest(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(\n"
            "            pathlib.Path('value.txt').read_text().strip(), '5')\n"),
            "ci_extra.py": RUN_TESTS_PY})
        fx.branch("pr/2", {"value.txt": "7\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(1, "pr/1", ready_at=1.0,
                          entry_run=self.entry(fx, "pr/1", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        # order is PR 2 then PR 1, so the PR carrying the assertion is ejected
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [1])
        ejected = batch["ejects"][0]
        self.assertIn("tests/test_value.py", ejected["changed_test_files"])
        self.assertTrue(ejected["carries_test_change"])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "value.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "tests/test_value.py"))


class DerivedTest(TrainCase):
    """Rule 4: the declaration is the base's, and its files are never a lane's."""

    def test_a_pr_editing_a_declared_derived_file_is_left_out(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"inputs/p2.txt": "input 2\n", "counts.txt": "hand edit\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("derived path", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"),
                         fx.regenerate_at(fx.head(BASE_REF)))

    def test_a_pr_editing_the_declaration_is_left_out(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"derived.json": json.dumps({"derived": []}) + "\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("derived path", row["decision"])
        self.assertEqual(fx.show(fx.head(BASE_REF), "derived.json"),
                         fx.show(base, "derived.json"))

    def test_a_stale_derived_file_is_red(self):
        # a rule that must already match: the train may not regenerate it
        fx = self.fixture()
        doc = json.loads(fx.show(fx.head(BASE_REF), "derived.json"))
        doc["derived"][0]["regenerate"] = False
        fx.git_ok("checkout", "--quiet", BASE_REF)
        fx.write("derived.json", json.dumps(doc, indent=2) + "\n")
        fx.git_ok("add", "derived.json")
        fx.git_ok("commit", "--quiet", "-m", "declaration: check only")
        fx.git_ok("push", "--quiet", "origin", BASE_REF)
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["attempts"])
        self.assertIn("differs from its regeneration", batch["attempts"][0]["red"])
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [1])
        self.assertEqual(report["landed"], [])

    def test_a_corrupt_derived_rule_refuses(self):
        variants = {
            "not json": "{",
            "wrong shape": json.dumps({"derived": {"path": "x"}}),
            "unknown key": json.dumps({"derived": [{"path": "counts.txt",
                                                    "command": ["python"],
                                                    "mode": "x"}]}),
            "absolute path": json.dumps({"derived": [{"path": "C:/x", "command": ["p"]}]}),
            "traversal": json.dumps({"derived": [{"path": "../x", "command": ["p"]}]}),
            "no command": json.dumps({"derived": [{"path": "counts.txt"}]}),
            "not a list": json.dumps({"derived": 5}),
            "extra top-level": json.dumps({"derived": [], "other": 1}),
        }
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        last = None
        for name, text in variants.items():
            with self.subTest(name):
                tag = name.replace(" ", "-")
                fx.git_ok("checkout", "--quiet", "-B", f"bad-{tag}", BASE_REF)
                fx.write("derived.json", text)
                fx.git_ok("add", "derived.json")
                fx.git_ok("commit", "--quiet", "-m", f"rule: {name}")
                fx.git_ok("push", "--quiet", "--force", "origin", f"bad-{tag}")
                last = fx.head(f"bad-{tag}")
                with self.assertRaises(mt.TrainRefused):
                    mt.read_derived(repo, last)
        # and through the train, on the last bad base: nothing lands
        fx.move_base(last)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx, host=host, runner=runner).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertEqual(report["landed"], [])

    def test_the_absent_declaration_is_no_rule(self):
        fx = self.fixture(derived=False)
        base = fx.head(BASE_REF)
        repo = mt.ScratchRepo(fx.remote, fx.root / "scratch")
        self.assertEqual(mt.read_derived(repo, base), ())


class DropTest(TrainCase):
    """R23 (5.1): a change lost from either parent is named."""

    def _conflicting(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"src/app.txt": "one\n"})
        fx.branch("pr/2", {"src/app.txt": "two\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        return fx, host, runner, repo, entries

    def test_dropped_change_is_named_and_stops_the_batch(self):
        for side, lost in (("batch", "two"), ("pr", "one")):
            with self.subTest(take=side):
                fx, host, runner, repo, entries = self._conflicting()
                entries[1] = mt.QueueEntry(
                    2, "pr/2", entry_run=entries[1].entry_run,
                    resolution=mt.Resolution(take={"src/app.txt": side}))
                report = self.train(fx).run(lambda: entries)
                self.assertIsNotNone(report["refused"])
                self.assertIn("src/app.txt", report["refused"])
                self.assertIn("not declared", report["refused"])
                self.assertEqual(report["landed"], [])
                self.assertIsNone(fx.show(fx.head(BASE_REF), "src/app.txt"))

    def test_a_declared_drop_lands_and_is_recorded(self):
        for side, reason in (("batch", "the first wording is the ruled one"),
                             ("pr", "the second wording is the ruled one")):
            with self.subTest(take=side):
                fx, host, runner, repo, entries = self._conflicting()
                entries[1] = mt.QueueEntry(
                    2, "pr/2", entry_run=entries[1].entry_run,
                    resolution=mt.Resolution(take={"src/app.txt": side},
                                             dropped={"src/app.txt": reason}))
                report = self.train(fx).run(lambda: entries)
                self.assertIsNone(report["refused"], report)
                batch = self.batch(report)
                self.assertTrue(batch["landed"])
                self.assertEqual(len(batch["dropped_changes"]), 1)
                drop = batch["dropped_changes"][0]
                self.assertEqual(drop["path"], "src/app.txt")
                self.assertEqual(drop["side"], "pr" if side == "batch" else "batch")
                self.assertEqual(drop["pr"], 2)


class BaseRefTest(TrainCase):
    """R24 (5.1): a base-ref test green in its PR fails on the frozen base."""

    def test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"feature.txt": "feature\n"})
        fx.branch("pr/2", {"base_ref_helper.py": BASE_REF_HELPER,
                           "ci_extra.py": (
                               "import sys\n"
                               "from base_ref_helper import read_base\n"
                               "if read_base('feature.txt') is not None:\n"
                               "    print('the base ref already carries feature.txt')\n"
                               "    sys.exit(1)\n"
                               "sys.exit(0)\n")})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        # green in its own PR: the base ref does not carry feature.txt yet
        own = [call for call in runner.calls if call["label"] == "entry"][1]
        self.assertEqual(own["status"], mt.GREEN)
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        red = [attempt for attempt in batch["attempts"]
               if attempt["status"] == mt.RED]
        self.assertTrue(red, "the composed run must be red on the frozen base")
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "feature.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "ci_extra.py"))


class StaleHeadTest(TrainCase):
    """Rule 7: no landing on a moved integration head."""

    def test_moved_head_is_void_and_recomposed(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        outside = fx.branch("outside", {"outside.txt": "landed elsewhere\n"},
                            commit_derived=True)
        entries = self.queue(fx, prs)
        moving = MoveOnMergeHost(fx.remote, runs_dir=self.runs, base_ref=BASE_REF,
                                 move_to=outside)
        report = self.train(fx, host=moving).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        self.assertEqual(len(report["batches"]), 2)
        first, second = report["batches"]
        self.assertTrue(first["void"])
        self.assertIn("base moved", first["void_reason"])
        self.assertEqual(second["base_sha"], outside)
        self.assertTrue(second["landed"])
        self.assertEqual([merge["head"] for merge in moving.merges],
                         [second["composed_sha"]])
        landed = fx.head(BASE_REF)
        self.assertIsNotNone(fx.show(landed, "outside.txt"))
        self.assertEqual(fx.tree(landed), second["composed_tree"])

    def test_readback_pages_when_the_host_cannot_refuse(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        outside = fx.branch("outside", {"outside.txt": "landed elsewhere\n"})
        entries = self.queue(fx, prs)
        host = LandedElsewhereHost(fx.remote, runs_dir=self.runs, base_ref=BASE_REF,
                                   land_at=outside)
        report = self.train(fx, host=host).run(lambda: entries)
        self.assertTrue(report["batches"])
        batch = report["batches"][0]
        self.assertTrue(batch["pages"])
        self.assertIn("not the tested tree", batch["pages"][0])
        self.assertFalse(batch["landed"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(report["pages"], batch["pages"])


class ReadFailTest(TrainCase):
    """A train that cannot read a head, a run or a rule refuses to land."""

    def test_an_unreadable_head_refuses(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        entries = [mt.QueueEntry(1, "pr/missing", entry_run="run-001")]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("read_head", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_an_unreadable_run_refuses(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self.derived_prs(fx, (1,))
        entries = [mt.QueueEntry(1, "pr/1", entry_run="run-404")]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("cannot be read", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_no_other_run_state_is_green(self):
        for status in ("pending", "cancelled", "unknown", "error", ""):
            with self.subTest(status=status):
                fx = self.fixture()
                host, runner, repo = self.setup(fx)
                prs = self.derived_prs(fx, (1,))
                entries = self.queue(fx, prs)
                report = self.train(
                    fx, runner=StatusRunner(runner, self.runs, status)).run(
                        lambda: entries)
                self.assertIsNotNone(report["refused"])
                self.assertIn("never success", report["refused"])
                self.assertEqual(report["landed"], [])

    def test_a_run_for_another_sha_is_refused(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        base = fx.head(BASE_REF)
        entries = self.queue(fx, prs)
        report = self.train(fx, runner=OtherHeadRunner(runner, base)).run(
            lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("union without its own run", report["refused"])
        self.assertEqual(report["landed"], [])


class DryRunTest(TrainCase):
    """The default is a dry run; landing needs the flag and the holder."""

    def test_dry_run_writes_nothing_remote(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        entries = self.queue(fx, prs)
        base = fx.head(BASE_REF)
        train = self.train(fx, land=False)
        report = train.run(lambda: entries)
        self.assertTrue(report["dry_run"])
        self.assertEqual(train.pushes, [])
        self.assertEqual(runner.calls[-1]["label"], "entry")
        self.assertEqual(host.merges, [])
        self.assertEqual(host.opens, [])
        self.assertEqual(fx.head(BASE_REF), base)
        batch = self.batch(report)
        self.assertEqual(batch["would_merge"], [1, 2])
        self.assertIsNone(batch["run"])
        self.assertTrue(batch["composed_sha"])

    def test_landing_needs_the_flag(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        no_lease = self.train(fx, land=True, lease=None)
        report = no_lease.run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("no remote-write holder", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_a_second_holder_is_refused(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        self.lease.acquire("someone-else")
        try:
            report = self.train(fx).run(lambda: entries)
        finally:
            self.lease.release("someone-else")
        self.assertIsNotNone(report["refused"])
        self.assertIn("busy", report["refused"])
        self.assertEqual(report["landed"], [])


class CliTest(TrainCase):
    """The script itself: a dry run by default, a local landing with --land."""

    def _run(self, fx, entries, land):
        queue = fx.root / "queue.json"
        queue.write_text(json.dumps({"prs": [
            {"number": entry.number, "ref": entry.ref,
             "entry_run": entry.entry_run, "ready_at": entry.ready_at,
             "depends_on": list(entry.depends_on)} for entry in entries]}),
            encoding="utf-8")
        out = StringIO()
        command = f'"{sys.executable}" ci.py'
        with redirect_stdout(out):
            code = mt.main(["--remote", str(fx.remote),
                            "--work", str(fx.root / "cli-work"),
                            "--runs", str(self.runs),
                            "--queue", str(queue), "--base-ref", BASE_REF,
                            "--run-cmd", command]
                           + (["--land"] if land else []))
        return code, out.getvalue()

    def test_the_cli_dry_run_is_the_default(self):
        fx = self.fixture()
        self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        base = fx.head(BASE_REF)
        code, text = self._run(fx, entries, land=False)
        self.assertEqual(code, 0, text)
        self.assertIn("would_merge", text)
        self.assertEqual(fx.head(BASE_REF), base)

    def test_the_cli_lands_on_a_local_remote(self):
        fx = self.fixture()
        self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        code, text = self._run(fx, entries, land=True)
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))


if __name__ == "__main__":
    unittest.main()
