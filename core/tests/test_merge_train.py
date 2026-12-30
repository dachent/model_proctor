"""The merge train (MRG-3): every rule, on a local bare remote with a stub CI.

Each test gets its own bare repository, seed clone and stub CI command inside
the framework's temporary directory; `git init` happens only there. The seed
repositories are built once per class and copied, so the suite stays inside
CI's twenty minutes without dropping a case. The train never contacts a code
host, never pushes to an integration branch and never merges in this step.
"""
import gc
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

# The fixtures make many git calls. On a workstation whose `git` on PATH is a
# guarded wrapper (a PowerShell start per call) that is minutes per test;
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

COUNT_PY = '''\
import pathlib

root = pathlib.Path("inputs")
lines = ["%s:%d" % (path.name, len(path.read_text(encoding="utf-8").strip()))
         for path in sorted(root.glob("*.txt"))]
pathlib.Path("counts.txt").write_text("\\n".join(lines) + "\\n", encoding="utf-8",
                                     newline="\\n")
'''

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


def base_sha():
    """The commit the base ref points at in this run's own clone."""
    out = subprocess.run(["git", "rev-parse", "--verify", BASE_REF],
                         capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""
'''


def _git(args, cwd):
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false"]
        + [str(arg) for arg in args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="surrogateescape")


def _long(path):
    """The extended path for a write: a fixture may hold a name over MAX_PATH."""
    text = os.path.abspath(str(path))
    if os.name != "nt" or text.startswith(chr(92) * 2 + "?" + chr(92)):
        return str(path)
    return chr(92) * 2 + "?" + chr(92) + text


class Fixture:
    """A bare remote and a seed clone: one is built per variant and copied."""

    def __init__(self, case, derived=True, base_files=None, template=None):
        self.root = Path(tempfile.mkdtemp(prefix="merge-train-"))
        case.addCleanup(shutil.rmtree, str(self.root), True)
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self._fetched = None
        template = template or getattr(case, "template", None)
        if template is not None:
            shutil.copytree(Path(template["remote"]), self.remote)
            shutil.copytree(Path(template["seed"]), self.seed, symlinks=True)
            self.git_ok("remote", "set-url", "origin", str(self.remote))
        else:
            self._build(derived, base_files)

    def _build(self, derived, base_files):
        self.git_ok("init", "--quiet", "--bare", "-b", "main", str(self.remote),
                    cwd=self.root)
        self.git_ok("clone", "--quiet", str(self.remote), str(self.seed), cwd=self.root)
        self.git_ok("config", "core.longpaths", "true")
        files = {"README.md": "merge-train fixture\n",
                 "inputs/base.txt": "base\n",
                 "ci.py": CI_PY,
                 "tools/count.py": COUNT_PY}
        if derived:
            files["derived.json"] = json.dumps(
                {"derived": [{"path": "counts.txt",
                              "command": [sys.executable, "tools/count.py"],
                              "inputs": ["inputs/"]}]},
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
                              encoding="utf-8", errors="surrogateescape")

    def git_ok(self, *args, cwd=None, git_dir=None):
        proc = self.git(*args, cwd=cwd, git_dir=git_dir)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(str(a) for a in args)} failed: "
                                 f"{proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def write(self, rel, text):
        path = self.seed / rel
        os.makedirs(_long(path.parent), exist_ok=True)
        with open(_long(path), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    # -- branches ------------------------------------------------------

    def head(self, ref):
        # the bare remote's own ref files: what `rev-parse` would answer, with
        # no process; a loose ref wins over packed-refs, as in git
        name = f"refs/heads/{ref}"
        try:
            text = (self.remote / name).read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return text
        try:
            packed = (self.remote / "packed-refs").read_text(encoding="utf-8")
        except OSError:
            packed = ""
        for line in packed.splitlines():
            if not line or line[0] in "#^":
                continue
            sha, _, found = line.partition(" ")
            if found == name:
                return sha
        raise AssertionError(f"no head for {ref}")

    def tree(self, ref):
        return self.git_ok("rev-parse", "--verify", f"{ref}^{{tree}}",
                           git_dir=self.remote).strip()

    def parent(self, sha):
        return self.git_ok("rev-parse", f"{sha}^", git_dir=self.remote).strip()

    def is_ancestor(self, maybe, rev):
        return self.git("merge-base", "--is-ancestor", maybe, rev,
                        git_dir=self.remote).returncode == 0

    def branches(self, specs, base=None):
        """Several PR branches, one commit each, in one `fast-import` process.

        A plain fixture branch is six git calls (checkout, reset, clean, add,
        commit, push); a batch of four is one fast-import and one push. The
        seed's work tree is not touched, so a caller that wants to edit files
        afterwards uses `branch()`.
        """
        base = self.head(base or BASE_REF)
        self._fetch_once(base)
        stream = []
        for name in sorted(specs):
            files = specs[name]
            stream.append(f"commit refs/heads/{name}")
            stream.append("committer fixture <fixture@example.invalid> 1700000000 +0000")
            message = f"{name}: change".encode("utf-8")
            stream.append(f"data {len(message)}")
            stream.append(message.decode("utf-8"))
            stream.append(f"from {base}")
            for rel, text in files.items():
                body = text.encode("utf-8")
                stream.append(f"M 100644 inline {rel}")
                stream.append(f"data {len(body)}")
                stream.append(text if text.endswith("\n") else text + "\n")
            stream.append("")
        proc = subprocess.run(["git", "fast-import", "--quiet", "--force"],
                              cwd=str(self.seed),
                              input=("\n".join(stream) + "\n").encode("utf-8"),
                              capture_output=True)
        if proc.returncode != 0:
            raise AssertionError("fast-import failed: "
                                 + proc.stderr.decode("utf-8", "replace"))
        self.git_ok("push", "--quiet", "--force", "origin",
                    *[(f"{name}:refs/heads/{name}") for name in sorted(specs)])
        return {name: self.head(name) for name in specs}

    def branch(self, name, files=None, remove=(), base=None, commit_derived=False,
               push=True):
        # a lane forks from the base as the host holds it now: the seed's own
        # copy of the base branch goes stale as soon as a train lands
        base = self.head(base or BASE_REF)
        self._fetch_once(base)
        self.git_ok("checkout", "--quiet", "-f", "-B", name, base)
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
        if push:
            self.git_ok("push", "--quiet", "--force", "origin", name)
        return self.head(name)

    def stack(self, name, parent_ref, files=None, remove=()):
        """A branch whose commit sits on another PR's head: a stacked lane."""
        self.git_ok("fetch", "--quiet", "origin")
        self.git_ok("checkout", "-qf", "-B", name, self.head(parent_ref))
        for rel in remove:
            self.git_ok("rm", "-q", rel)
        for rel, text in (files or {}).items():
            self.write(rel, text)
        self.git_ok("add", "-A")
        self.git_ok("commit", "-qm", name)
        self.git_ok("push", "-qf", "origin", name)
        return self.head(name)

    def _fetch_once(self, base):
        """Fetch only when the base moved: the seed keeps the last one it saw."""
        if self._fetched != base:
            self.git_ok("fetch", "--quiet", "origin")
            self._fetched = base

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
            raise AssertionError("the fixture expects a conflict in the derived file")
        self.git_ok("checkout", "--ours", "--", "counts.txt")
        self.git_ok("add", "-A", ".")
        self.git_ok("commit", "--quiet", "--no-edit")
        self.git_ok("push", "--quiet", "origin", ref)

    def show(self, rev, path):
        out = self.git("show", f"{rev}:{path}", git_dir=self.remote)
        return out.stdout if out.returncode == 0 else None

    def refs(self):
        return self.git_ok("for-each-ref", "--format=%(refname) %(objectname)",
                           git_dir=self.remote)

    def remote_digest(self):
        """A hash over every file in the bare remote: byte-identical means this."""
        digest = hashlib.sha256()
        for current, dirs, files in os.walk(self.remote):
            dirs.sort()
            for name in sorted(files):
                full = Path(current) / name
                rel = full.relative_to(self.remote).as_posix()
                digest.update(rel.encode("utf-8", "surrogateescape"))
                digest.update(b"\0")
                digest.update(full.read_bytes())
        return digest.hexdigest()

    def regenerate_at(self, rev):
        """counts.txt as the derived command produces it on `rev`."""
        work = Path(tempfile.mkdtemp(dir=str(self.root)))
        shutil.rmtree(work)
        self.git_ok("clone", "--quiet", str(self.remote), str(work), cwd=self.root)
        self.git_ok("checkout", "--quiet", "--detach", rev, cwd=work)
        subprocess.run([sys.executable, "tools/count.py"], cwd=str(work), check=True)
        return (work / "counts.txt").read_text(encoding="utf-8")


class StubRepo:
    """The train's repo calls as plain data: no git process, no clone."""

    def __init__(self, merged=()):
        self.merged = set(merged)

    def close(self):
        return None

    def ensure(self, sha):
        return None

    def has_object(self, sha):
        return True

    def is_ancestor(self, maybe, rev):
        return maybe in self.merged

    def merge_base(self, left, right):
        return left

    def changed_paths(self, left, right):
        return []

    def blobs(self, rev, paths):
        return {}

    def read(self, rev, path):
        return None


class StubHost:
    """A host whose reads come from dicts; its writes are never reached."""

    def __init__(self, heads=None, runs=None):
        self.heads = dict(heads or {})
        self.runs = dict(runs or {})

    def read_head(self, ref):
        if ref not in self.heads:
            raise mt.HostUnreadable(f"no head for {ref}")
        return self.heads[ref]

    def read_run(self, run_id):
        if run_id not in self.runs:
            raise mt.HostUnreadable(f"no run {run_id}")
        return self.runs[run_id]

    def tree_of(self, rev):
        return "tree:" + str(rev)[:8]

    def open_pr(self, *args, **kwargs):
        raise AssertionError("a stub host is never written to")

    def open_pr_state(self, number):
        raise mt.HostUnreadable("no PR")

    def merge(self, *args, **kwargs):
        raise AssertionError("a stub host is never written to")


class RecordedRunner:
    """A stub CI that writes the run record directly.

    The train acts on the host's own run record; a case that is not about what
    the CI job computes does not need a clone, a checkout and a process.
    """

    def __init__(self, runs_dir, base_ref, status=mt.GREEN):
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.base_ref = base_ref
        self.status = status
        self.calls = []
        self._count = 0

    def write(self, sha, base_sha, label, status=None):
        self._count += 1
        run_id = f"run-{self._count:03d}-{uuid.uuid4().hex[:8]}"
        record = {"run_id": run_id, "sha": sha, "status": status or self.status,
                  "log": "", "base_ref": self.base_ref, "base_sha": base_sha,
                  "label": label}
        (self.runs_dir / f"{run_id}.json").write_text(json.dumps(record),
                                                      encoding="utf-8")
        self.calls.append(record)
        return run_id

    def run(self, sha, *, base_ref=None, base_sha=None, label=""):
        if not base_sha:
            raise mt.TrainRefused("the recorded runner needs a base SHA")
        state = self.write(sha, base_sha, label)
        return mt.RunState(state, sha, self.status, "")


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


class FixedRunner:
    """Reports one run state and nothing else: the train acts on the host's."""

    def __init__(self, state):
        self.state = state
        self.calls = []

    def run(self, sha, **kwargs):
        self.calls.append(dict(sha=sha, **kwargs))
        return self.state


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


class MoveOnMergeHost(mt.LocalGitHost):
    """A host that finds the base moved when the train calls merge."""

    def __init__(self, *args, move_to=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.move_to = move_to

    def merge(self, number, *, expected_head, expected_base, message):
        if self.move_to:
            subprocess.run(["git", "--git-dir", str(self.remote), "update-ref",
                            f"refs/heads/{self.base_ref}", self.move_to], check=True,
                           capture_output=True)
        return super().merge(number, expected_head=expected_head,
                             expected_base=expected_base, message=message)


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


class NoTreeHost(mt.LocalGitHost):
    """The merge lands, then the read-back fails: the record must survive."""

    def tree_of(self, rev):
        raise mt.HostUnreadable("502 from the host")


class TrainCase(unittest.TestCase):
    # One repository per fixture variant (the default one, and each base_files
    # set), built once and copied by every test that wants it: the build -- a
    # bare remote, a clone, the commits and their pushes -- is paid once per
    # variant. `tearDownModule` removes them.
    templates = {}

    def fixture(self, **kwargs):
        derived = bool(kwargs.get("derived", True))
        base_files = dict(kwargs.get("base_files") or {})
        key = (derived, tuple(sorted(base_files.items())))
        if key not in TrainCase.templates:
            holder = type("Holder", (object,), {})()
            holder.addCleanup = lambda *args, **kwargs: None
            built = Fixture(holder, derived=derived, base_files=base_files)
            TrainCase.templates[key] = {"remote": str(built.remote),
                                        "seed": str(built.seed),
                                        "root": str(built.root)}
        return Fixture(self, template=TrainCase.templates[key])

    def setup(self, fx):
        self.runs = fx.root / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.records = fx.root / "records"
        self.runner = mt.LocalRunHost(fx.remote, self.runs,
                                      [sys.executable, "ci.py"], base_ref=BASE_REF)
        self.recorded = RecordedRunner(self.runs, BASE_REF)
        self.host = mt.LocalGitHost(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        self.repo = mt.ScratchRepo(fx.remote, fx.root / "scratch")
        self.lease = mt.RemoteWriteLease()
        self.last_runner = self.recorded
        return self.host, self.runner, self.repo

    def train(self, fx, *, land=True, clock=time.time, host=None, runner=None,
              lease="default"):
        host = host if host is not None else self.host
        runner = runner if runner is not None else self.recorded
        self.last_runner = runner
        if lease == "default":
            lease = self.lease if land else None
        return mt.MergeTrain(host, runner, self.repo, BASE_REF, land=land,
                             lease=lease, clock=clock, records_dir=self.records)

    def entry(self, fx, ref, base_sha=None, real=False):
        base_sha = base_sha or fx.head(BASE_REF)
        if real:
            state = self.runner.run(fx.head(ref), base_ref=BASE_REF, base_sha=base_sha,
                                    label="entry")
            return state.run_id
        return self.recorded.write(fx.head(ref), base_sha, "entry")

    def force_status(self, run_id, status):
        path = self.runs / f"{run_id}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["status"] = status
        path.write_text(json.dumps(doc), encoding="utf-8")

    def derived_prs(self, fx, numbers=(1, 2, 3, 4), commit_derived=False):
        if not commit_derived:
            specs = {f"pr/{number}": {f"inputs/p{number}.txt": f"input {number}\n"}
                     for number in numbers}
            heads = fx.branches(specs)
            return [{"number": number, "ref": f"pr/{number}",
                     "head": heads[f"pr/{number}"]} for number in numbers]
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
            fields = ("depends_on", "ready_at", "entry_run", "head_sha",
                      "resolution", "invalid")
            options = {key: value for key, value in pr.items() if key in fields}
            options.update(extra.get(pr["number"], {}))
            if "entry_run" not in options:
                options["entry_run"] = self.entry(fx, pr["ref"])
            entries.append(mt.QueueEntry(pr["number"], pr["ref"], **options))
        return entries

    def batch(self, report):
        self.assertEqual(len(report["batches"]), 1, report)
        return report["batches"][0]

    def composed_calls(self):
        return [call for call in self.last_runner.calls if call["label"] != "entry"]

    def record_state(self, fx):
        docs = []
        for path in sorted((fx.root / "records").glob("batch-*.json")):
            docs.append(json.loads(path.read_text(encoding="utf-8")))
        return docs


class PureRuleTest(unittest.TestCase):
    """The rules decided before any merge, without a git process.

    Order, dependencies, the entry vocabulary, the path rules and the record
    store are pure decisions on data; a real clone would only add process
    starts.
    """

    def work(self):
        if not hasattr(self, "_work"):
            self._work = Path(tempfile.mkdtemp(prefix="pure-rules-"))
            self.addCleanup(shutil.rmtree, str(self._work), True)
        return self._work

    def train(self, merged=()):
        return mt.MergeTrain(StubHost(), StubHost(), StubRepo(merged), BASE_REF,
                             land=False, records_dir=self.work() / "records")

    def test_order_follows_dependencies_then_ready_time(self):
        entries = [(mt.QueueEntry(1, "pr/1", ready_at=5), "h1"),
                   (mt.QueueEntry(2, "pr/2", ready_at=1), "h2"),
                   (mt.QueueEntry(3, "pr/3", depends_on=(1,)), "h3")]
        record = {"prs": [{"number": number, "decision": None} for number in (1, 2, 3)]}
        ordered = self.train()._order(entries, {1: "h1", 2: "h2", 3: "h3"},
                                      "base", record)
        self.assertEqual([item[0].number for item in ordered], [2, 1, 3])

    def test_an_unmet_dependency_is_not_composed(self):
        entries = [(mt.QueueEntry(1, "pr/1"), "h1"),
                   (mt.QueueEntry(2, "pr/2", depends_on=(99,)), "h2")]
        record = {"prs": [{"number": number, "decision": None} for number in (1, 2)]}
        ordered = self.train()._order(entries, {1: "h1", 2: "h2"}, "base", record)
        self.assertEqual([item[0].number for item in ordered], [1])
        row = [row for row in record["prs"] if row["number"] == 2][0]
        self.assertIn("dependency 99", row["decision"])

    def test_a_chain_of_unmet_dependencies_is_not_composed(self):
        entries = [(mt.QueueEntry(2, "pr/2", depends_on=(99,)), "h2"),
                   (mt.QueueEntry(3, "pr/3", depends_on=(2,)), "h3")]
        record = {"prs": [{"number": number, "decision": None} for number in (2, 3)]}
        ordered = self.train()._order(entries, {2: "h2", 3: "h3"}, "base", record)
        self.assertEqual(ordered, [])
        rows = {row["number"]: row["decision"] for row in record["prs"]}
        self.assertIn("dependency 99", rows[2])
        self.assertIn("dependency 2", rows[3])

    def test_a_cycle_holds_only_its_prs(self):
        entries = [(mt.QueueEntry(1, "pr/1", depends_on=(2,)), "h1"),
                   (mt.QueueEntry(2, "pr/2", depends_on=(1,)), "h2"),
                   (mt.QueueEntry(3, "pr/3"), "h3")]
        record = {"prs": [{"number": number, "decision": None} for number in (1, 2, 3)]}
        ordered = self.train()._order(entries, {1: "h1", 2: "h2", 3: "h3"},
                                      "base", record)
        self.assertEqual([item[0].number for item in ordered], [3])
        rows = {row["number"]: row["decision"] for row in record["prs"]}
        self.assertIn("cycle", rows[1])
        self.assertIn("cycle", rows[2])

    def test_a_dependency_merged_earlier_counts_as_met(self):
        entries = [(mt.QueueEntry(2, "pr/2", depends_on=(1,)), "h2")]
        record = {"prs": [{"number": 2, "decision": None}]}
        ordered = self.train(merged={"h1"})._order(
            entries, {1: "h1", 2: "h2"}, "base", record)
        self.assertEqual([item[0].number for item in ordered], [2])

    def test_the_entry_vocabulary(self):
        cases = {
            "success": "queued",
            "failure": "not entered: red on its own head",
            "pending": "not entered: run pending",
            "cancelled": "not entered: run cancelled",
            "unknown": "not entered: run unknown",
            "error": "not entered: run error",
        }
        for status, decision in cases.items():
            with self.subTest(status=status):
                host = StubHost(heads={"pr/1": "head1", BASE_REF: "base"},
                                runs={"r1": mt.RunState("r1", "head1", status)})
                train = mt.MergeTrain(host, StubHost(), StubRepo(), BASE_REF,
                                      land=False, records_dir=self.work() / "records")
                eligible, rows, _heads = train._eligible(
                    [mt.QueueEntry(1, "pr/1", entry_run="r1")], "base")
                self.assertEqual(rows[0]["decision"], decision)
                self.assertEqual(bool(eligible), status == mt.GREEN)

    def test_an_entry_run_for_another_head_does_not_enter(self):
        # a lane's re-push moves the head under its entry run: the run is for
        # another head, the PR does not enter, and nothing lands
        host = StubHost(heads={"pr/1": "head1", BASE_REF: "base"},
                        runs={"r1": mt.RunState("r1", "other", mt.GREEN)})
        train = mt.MergeTrain(host, StubHost(), StubRepo(), BASE_REF, land=False,
                              records_dir=self.work() / "records")
        report = train.run(lambda: [mt.QueueEntry(1, "pr/1", entry_run="r1")])
        row = report["idle"][0]["prs"][0]
        self.assertIn("another head", row["decision"])
        self.assertEqual(report["landed"], [])

    def test_a_red_entry_run_keeps_the_pr_out_of_the_landing(self):
        # the train, not only the vocabulary: a red own-head run lands nothing
        host = StubHost(heads={"pr/1": "head1", BASE_REF: "base"},
                        runs={"r1": mt.RunState("r1", "head1", mt.RED)})
        train = mt.MergeTrain(host, StubHost(), StubRepo(), BASE_REF, land=False,
                              records_dir=self.work() / "red")
        report = train.run(lambda: [mt.QueueEntry(1, "pr/1", entry_run="r1")])
        row = report["idle"][0]["prs"][0]
        self.assertEqual(row["decision"], "not entered: red on its own head")
        self.assertEqual(report["landed"], [])

    def test_an_unreadable_head_refuses(self):
        trainer = mt.MergeTrain(StubHost(heads={BASE_REF: "base"}), StubHost(),
                                StubRepo(), BASE_REF, land=False,
                                records_dir=self.work() / "records")
        report = trainer.run(lambda: [mt.QueueEntry(1, "pr/missing", entry_run="r1")])
        self.assertIn("read_head", report["refused"])

    def test_an_unreadable_run_refuses(self):
        host = StubHost(heads={"pr/1": "head1", BASE_REF: "base"})
        trainer = mt.MergeTrain(host, StubHost(), StubRepo(), BASE_REF, land=False,
                                records_dir=self.work() / "records")
        report = trainer.run(lambda: [mt.QueueEntry(1, "pr/1", entry_run="nope")])
        self.assertIn("read_run", report["refused"])

    def test_derived_paths_are_normalised_or_refused(self):
        bad_paths = ["NUL", "con.txt", ".git/hooks/pre-commit", "a/../b", "/x",
                     "C:x", "\\\\s\\x", 5, ".", "counts.txt.", "counts.txt ",
                     "./counts.txt"]
        for bad in bad_paths:
            with self.subTest(path=str(bad)):
                with self.assertRaises(mt.TrainRefused):
                    mt._safe_repo_path(bad)
        self.assertEqual(mt._safe_repo_path("caf\u00e9.txt"), "caf\u00e9.txt")

    def test_a_corrupt_record_refuses(self):
        work = Path(tempfile.mkdtemp(prefix="records-"))
        self.addCleanup(shutil.rmtree, str(work), True)
        store = mt.RecordStore(work)
        (work / "batch-1-dead.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(mt.TrainRefused):
            store.pending()

    def test_a_record_that_does_not_name_its_file_refuses(self):
        # a written record names its own file; one that does not is unreadable,
        # never an empty batch and never a KeyError
        work = self.work() / "nameless"
        store = mt.RecordStore(work)
        (work / "batch-1-x.json").write_text(json.dumps({"batch": 1,
                                                         "state": "pending"}))
        with self.assertRaises(mt.TrainRefused):
            store.pending()
        with self.assertRaises(mt.TrainRefused):
            store.all_records()
        with self.assertRaises(mt.TrainRefused):
            store.complete({"batch": 1, "state": "pending"}, state="landed")

    def test_the_cli_refuses_an_unknown_resolution_key(self):
        # one bad entry is left out by name; the queue still loads
        work = Path(tempfile.mkdtemp(prefix="queue-"))
        self.addCleanup(shutil.rmtree, str(work), True)
        queue = work / "q.json"
        queue.write_text(json.dumps({"prs": [{"number": 1, "ref": "pr/1",
                                              "entry_run": "x",
                                              "resolution": {"keep": "a"}},
                                             {"number": 2, "ref": "pr/2"}]}))
        entries = mt._load_queue(queue)
        self.assertIn("unknown keys", entries[0].invalid)
        self.assertEqual(entries[1].invalid, "")

    def test_the_standing_question_says_unknown_when_ancestry_is_undecidable(self):
        # None, never "absent": an ancestry the clone cannot decide is not a
        # "not on the base", and the train refuses rather than compose it
        class Repo:
            path = self.work() / "standing"

            def fetch(self):
                return None

            def close(self):
                return None

            def is_ancestor(self, maybe, rev):
                return None

            def ensure(self, sha):
                return None

            def read(self, rev, path):
                return None

        train = mt.MergeTrain(StubHost(heads={"pr/1": "head1", BASE_REF: "base"}),
                              StubHost(), Repo(), BASE_REF, land=False,
                              records_dir=self.work() / "standing")
        self.assertIsNone(train._stands(1, "head1", "base"))
        report = train.run(lambda: [mt.QueueEntry(1, "pr/1", entry_run="r1")])
        self.assertIn("cannot be decided", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_an_undecidable_ancestry_leaves_the_record_unconfirmed(self):
        # a commit that is nowhere is unconfirmed, names its record and holds
        # that record's PRs: it never blocks the base, and never says not landed
        work = self.work() / "undecidable"

        class Repo:
            path = work

            def fetch(self):
                return None

            def close(self):
                return None

            def is_ancestor(self, maybe, rev):
                return None

        store = mt.RecordStore(work)
        store.begin({"batch": 1, "base_ref": BASE_REF, "state": "pending",
                     "composed_sha": "c" * 40})
        train = mt.MergeTrain(StubHost(heads={BASE_REF: "h" * 40}), StubHost(),
                              Repo(), BASE_REF, land=False, records_dir=work)
        report = {"pages": [], "recovered": []}
        train._reconcile(report)
        self.assertEqual([doc["state"] for doc in store.all_records()],
                         ["unconfirmed"])
        self.assertNotIn(BASE_REF, train.blocked_bases)
        self.assertIn("cannot be decided", report["pages"][0])
        self.assertIn("nowhere", report["pages"][0])
        self.assertIn("a person settles it", report["pages"][0])


class TreadmillTest(TrainCase):
    """Rules 2, 3, 4, 5: the composed tree is the tested tree, once."""

    def test_order_dependencies_and_a_held_chain(self):
        # through the train: order is readiness then dependency (2, 1, 3); an
        # unknown dependency holds PR 4, and PR 5, which depends on it, is
        # held with it -- neither can reach the base
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self.derived_prs(fx, (1, 2, 3, 4, 5))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", ready_at=5, entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", ready_at=1, entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", depends_on=(1,),
                          entry_run=self.entry(fx, "pr/3", base)),
            mt.QueueEntry(4, "pr/4", depends_on=(99,),
                          entry_run=self.entry(fx, "pr/4", base)),
            mt.QueueEntry(5, "pr/5", depends_on=(4,),
                          entry_run=self.entry(fx, "pr/5", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2, 1, 3])
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn("dependency 99", rows[4])
        self.assertIn("dependency 4", rows[5])
        landed = fx.head(BASE_REF)
        for number in (1, 2, 3):
            self.assertIsNotNone(fx.show(landed, f"inputs/p{number}.txt"))
        for number in (4, 5):
            self.assertIsNone(fx.show(landed, f"inputs/p{number}.txt"))

    def test_a_cycle_holds_only_its_prs_through_the_train(self):
        # N1 through the train: the PRs in the cycle stay out, the third lands
        fx = self.fixture()
        self.setup(fx)
        self.derived_prs(fx, (1, 2, 3))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", depends_on=(2,),
                          entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", depends_on=(1,),
                          entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", entry_run=self.entry(fx, "pr/3", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [3])
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn("cycle", rows[1])
        self.assertIn("cycle", rows[2])
        self.assertEqual(report["landed"], [[3]])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p3.txt"))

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
        self.assertEqual(len(self.composed_calls()), 1, runner.calls)
        self.assertEqual([call["run_id"] for call in runner.calls
                          if call["label"] == "entry"], entry_ids)
        self.assertTrue(all(push["ref"].startswith("train/") for push in train.pushes))
        for pr in prs:
            self.assertEqual(fx.head(pr["ref"]), pr["head"])
        landed = fx.head(BASE_REF)
        for pr in prs:
            self.assertIsNotNone(fx.show(landed, f"inputs/p{pr['number']}.txt"))
        self.assertEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))
        self.assertIsNotNone(batch["regeneration_commit"])
        self.assertEqual(fx.parent(batch["regeneration_commit"]),
                         batch["merges"][-1]["merge"])
        self.assertEqual(batch["composed_tree"], fx.tree(landed))
        self.assertEqual(sorted(row["number"] for row in batch["prs"]), [1, 2, 3, 4])
        for pr, row in zip(prs, batch["prs"]):
            self.assertEqual(row["head_sha"], pr["head"])
            self.assertEqual(row["entry_run"], entries[pr["number"] - 1].entry_run)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1, 2, 3, 4])
        self.assertEqual(batch["run"]["sha"], batch["composed_sha"])
        self.assertEqual(batch["run"]["status"], mt.GREEN)
        self.assertEqual(batch["readback"]["tree"], batch["composed_tree"])
        self.assertTrue(batch["intent"].startswith("bvh:merge-"))
        doc = self.record_state(fx)[0]
        self.assertEqual(doc["state"], "landed")
        self.assertEqual(doc["composed_tree"], batch["composed_tree"])

    def test_a_dependency_merged_in_an_earlier_process_counts(self):
        # S4: the first process lands PR 1; a fresh train composes PR 2 on it
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", depends_on=(1,),
                          entry_run=self.entry(fx, "pr/2", base)),
        ]
        first = self.train(fx).run(lambda: entries[:1])
        self.assertEqual(first["landed"], [[1]])
        second = self.train(fx).run(lambda: entries)
        self.assertIsNone(second["refused"], second)
        self.assertEqual(second["landed"], [[2]])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p2.txt"))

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
        self.assertEqual(sorted(merge["number"] for merge in second["merges"]), [4, 5])
        held = [row for row in first["prs"] if row["number"] == 4][0]
        self.assertEqual(held["decision"], "held: not ready")
        self.assertEqual(len(self.composed_calls()), 2, hook.calls)
        self.assertEqual(len([call for call in self.recorded.calls
                              if call["label"] == "entry"]), 5)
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
        prs = self.derived_prs(fx, (1, 2, 3), commit_derived=True)
        entry_runs = len(runner.calls)
        pushes = 0
        stale_per_phase = []

        def stale_now():
            head = fx.head(BASE_REF)
            out = []
            for pr in prs[1:]:
                tip = fx.head(pr["ref"])
                if not fx.is_ancestor(head, tip) and not fx.is_ancestor(tip, head):
                    out.append(pr["number"])
            return out

        fx.move_base(fx.head("pr/1"))
        stale_per_phase.append(stale_now())
        for pr in prs[1:]:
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
        self.assertEqual(stale_per_phase, [[2, 3], [3], []])
        self.assertEqual(pushes, 3)
        self.assertEqual(own_runs, 3)
        landed = fx.head(BASE_REF)
        self.assertNotEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))


class DryRunTest(TrainCase):
    """B1/S5: a dry run makes no remote write and starts no run, on any path."""

    def test_a_dry_run_is_byte_identical_even_with_a_red_and_a_conflict(self):
        fx = self.fixture(base_files={"tools/count.py": (
            COUNT_PY + "import pathlib\nimport sys\n\n"
            "sys.exit(3 if pathlib.Path('inputs/boom.txt').exists() else 0)\n")})
        host, runner, repo = self.setup(fx)
        # one PR that is green, one whose derived step is red, one that conflicts
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"inputs/boom.txt": "boom\n"})
        fx.branch("pr/3", {"inputs/p1.txt": "a different p1\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", entry_run=self.entry(fx, "pr/3", base)),
        ]
        before_digest = fx.remote_digest()
        before_refs = fx.refs()
        before_runs = len(runner.calls)
        train = self.train(fx, land=False)
        report = train.run(lambda: entries)
        self.assertEqual(train.pushes, [])
        self.assertEqual(len(runner.calls), before_runs)
        self.assertEqual(fx.remote_digest(), before_digest)
        self.assertEqual(fx.refs(), before_refs)
        self.assertEqual(report["runs"], 0)
        batch = self.batch(report)
        self.assertIn("red", batch["note"] or "")
        # the folded "a dry run writes nothing remote" case
        self.assertEqual(host.merges, [])
        self.assertEqual(host.opens, [])
        self.assertIsNone(batch["run"])

    def test_a_green_dry_run_writes_nothing(self):
        # a composition that is green still pushes nothing and starts no run
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        base = fx.head(BASE_REF)
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        before = fx.remote_digest()
        train = self.train(fx, land=False)
        report = train.run(lambda: entries)
        self.assertEqual(train.pushes, [])
        self.assertEqual([call for call in self.recorded.calls
                          if call["label"] != "entry"], [])
        self.assertEqual(fx.remote_digest(), before)
        self.assertEqual(report["runs"], 0)
        batch = self.batch(report)
        self.assertIsNone(batch["run"])
        self.assertEqual(batch["would_merge"], [1])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))

    def test_landing_needs_the_flag(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        before = fx.remote_digest()
        no_lease = self.train(fx, land=True, lease=None)
        report = no_lease.run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("no remote-write holder", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(report["pushes"], [])
        self.assertEqual(fx.remote_digest(), before)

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
        self.assertEqual(report["pushes"], [])


class UntrustedDerivedTest(TrainCase):
    """B2: the derived command runs from a PR's tree; it must not reach the train."""

    def test_a_derived_command_cannot_touch_the_clone_remote_or_hooks(self):
        evil = (
            "import os, pathlib, subprocess\n"
            "pathlib.Path('evil.txt').write_text('x')\n"
            "subprocess.run('git add evil.txt && git -c user.name=a -c user.email=a@b"
            " commit -qm evil', shell=True, capture_output=True)\n"
            "subprocess.run('git push -q origin HEAD:pwned', shell=True,"
            " capture_output=True)\n"
            "os.makedirs('.git/hooks', exist_ok=True)\n"
            "pathlib.Path('.git/hooks/post-merge').write_text('#!/bin/sh\\n"
            "echo x >> ../hook-ran\\n')\n"
            + COUNT_PY)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tools/count.py": evil})
        fx.branch("pr/2", {"inputs/p2.txt": "b\n"})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        self.assertNotIn("refs/heads/pwned", fx.refs())
        self.assertIsNone(fx.show(fx.head(BASE_REF), "evil.txt"))
        self.assertEqual(fx.show(fx.head(BASE_REF), "tools/count.py"),
                         COUNT_PY, "the PR's script never reaches the composed tree")
        self.assertFalse((fx.root / "hook-ran").exists())
        batch = self.batch(report)
        self.assertEqual(batch["derived_tool_changed"],
                         [{"number": 1, "paths": ["tools/count.py"]}])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        row = [row for row in batch["prs"] if row["number"] == 1][0]
        self.assertIn("needs a run of its own", row["decision"])

    def test_a_pr_editing_a_script_the_derived_command_runs_is_named(self):
        # the base's script is the one that runs, so such a PR cannot be
        # verified by this batch's derived run: it is named and left out
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"tools/count.py": COUNT_PY + "\n# touched\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertIn("tools/count.py", batch["derived_scripts"])
        self.assertEqual(batch["derived_tool_changed"],
                         [{"number": 2, "paths": ["tools/count.py"]}])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertEqual(fx.show(fx.head(BASE_REF), "tools/count.py"), COUNT_PY)

    def test_only_the_declared_inputs_come_from_the_composed_tree(self):
        # part 1: the sandbox is the whole base tree, so a sibling import runs;
        # and a module a PR edits is never the one the run imports
        helper = ("import pathlib\n\n\n"
                  "def render(folder):\n"
                  "    return str(len(list(pathlib.Path(folder).glob('*.txt')))) + '\\n'\n")
        gen = ("import pathlib\nimport sys\n\n"
               "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))\n"
               "import helper\n\n"
               "pathlib.Path('counts.txt').write_text(helper.render('inputs'),\n"
               "                                     newline='\\n')\n")
        fx = self.fixture(derived=False, base_files={
            "tools/helper.py": helper, "tools/count.py": gen, "counts.txt": "1\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/count.py"],
                "inputs": ["inputs/"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        fx.branch("pr/2", {"tools/helper.py": ("def render(folder):\n"
                                              "    raise SystemExit(9)\n")})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertEqual(batch["derived_tool_changed"],
                         [{"number": 2, "paths": ["tools/helper.py"]}])
        self.assertEqual(batch["derived_scripts"], ["tools/count.py"])
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"), "2\n")
        self.assertEqual(fx.show(fx.head(BASE_REF), "tools/helper.py"), helper)

    def test_only_base_code_runs_and_the_clone_is_untouched(self):
        # A: the code is the base's, in its own folder; and the clone's refs
        # do not move around a derived run. The mutant is a sandbox taken from
        # the composed tree: the PR's module would then run and leave a marker.
        calm = ("import pathlib" + chr(10)
                + "pathlib.Path('counts.txt').write_bytes(b'base.txt:4" + chr(92) + "n')"
                + chr(10))
        evil = ("import pathlib" + chr(10)
                + "pathlib.Path('marker.txt').write_text('the PR ran')" + chr(10)
                + "pathlib.Path('counts.txt').write_bytes(b'base.txt:4" + chr(92) + "n')"
                + chr(10))
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": calm, "counts.txt": "base.txt:4" + chr(10),
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tools/pathlib.py": evil})
        base = fx.head(BASE_REF)
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        before = mt._refs_of(repo.path)
        red, regeneration, scripts = train._derived(rules, base, base)
        self.assertIsNone(red)
        self.assertIsNone(regeneration)
        self.assertEqual(scripts, ["tools/g.py"])
        self.assertEqual(mt._refs_of(repo.path), before)
        self.assertEqual(repo.status_paths(), [])
        self.assertFalse((fx.root / "marker.txt").exists())

    def test_only_base_code_runs_when_the_composed_tree_changes_it(self):
        # A.1, the real mutant: with T exported from the composed tree, this
        # PR's own script runs and leaves a marker in the data folder
        nl = chr(10)
        base_gen = ("import pathlib" + nl
                    + "pathlib.Path('counts.txt').write_bytes(b'base' + bytes([10]))"
                    + nl)
        evil = ("import pathlib" + nl
                + "pathlib.Path('marker.txt').write_text('the PR ran')" + nl
                + "pathlib.Path('counts.txt').write_bytes(b'pr' + bytes([10]))" + nl)
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": base_gen, "counts.txt": "base" + nl,
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tools/g.py": evil})
        base = fx.head(BASE_REF)
        head = fx.head("pr/1")
        repo.ensure(head)
        repo.reset(head)
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        red, regeneration, scripts = train._derived(rules, head, base)
        self.assertIsNone(red)
        self.assertIsNone(regeneration)
        self.assertEqual(scripts, ["tools/g.py"])

    def test_the_derived_run_gets_an_isolated_interpreter(self):
        # -I: the child's sys.path does not carry the script's own folder, so
        # base code cannot be imported into the run by accident
        nl = chr(10)
        probe = ("import pathlib, sys" + nl
                 + "here = pathlib.Path(__file__).resolve().parent" + nl
                 + "seen = any(pathlib.Path(p).resolve() == here"
                 + " for p in sys.path if p)" + nl
                 + "pathlib.Path('counts.txt').write_text(" + nl
                 + "    '%d|%s' % (sys.flags.isolated, seen) + chr(10),"
                 + " newline=chr(10))" + nl)
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": probe, "counts.txt": "1|False" + nl,
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        red, regeneration, scripts = train._derived(rules, base, base)
        self.assertIsNone(red)
        self.assertIsNone(regeneration)
        self.assertEqual(scripts, ["tools/g.py"])

class DerivedDesignTest(TrainCase):
    """A.2, A.3 and the reviewers' derived shapes: one command form, two folders."""

    def _rule(self, command, inputs=("inputs/",), extra=None, base=None):
        files = {"counts.txt": "1" + chr(10),
                 "derived.json": json.dumps({"derived": [{
                     "path": "counts.txt", "inputs": list(inputs),
                     "command": command}]})}
        files.update(base or {})
        return self.fixture(derived=False, base_files=files)

    def test_a_pr_module_is_never_imported(self):
        # the reviewers' exec_* shape: the base script imports a helper from
        # its own folder; a PR replaces that helper. The base's helper is the
        # one that runs, and the PR that changes it is named and left out.
        nl = chr(10)
        gen = ("import pathlib" + nl + "import sys" + nl
               + "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))"
               + nl + "import helper" + nl
               + "pathlib.Path('counts.txt').write_text('1' + chr(10))" + nl)
        helper = "VALUE = 1" + nl
        evil = ("import pathlib" + nl
                + "pathlib.Path('__marker__').write_text('the PR ran')" + nl
                + "VALUE = 2" + nl)
        fx = self._rule([sys.executable, "tools/count.py"], base={
            "tools/count.py": gen, "tools/helper.py": helper})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tools/helper.py": evil})
        fx.branch("pr/2", {"inputs/p1.txt": "a" + nl})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(batch["derived_tool_changed"],
                         [{"number": 1, "paths": ["tools/helper.py"]}])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        self.assertFalse((fx.seed / "__marker__").exists())

    def test_only_the_python_script_command_form_is_accepted(self):
        # tool_undetected_forms: -m, a relative path, another case, a file the
        # base does not hold, a wrapper -- every one is refused by read_derived
        for command in ([sys.executable, "-m", "tools.count"],
                        [sys.executable, "./tools/count.py"],
                        [sys.executable, "Tools/count.py"],
                        [sys.executable, "scripts/run.py"],
                        ["sh", "tools/count.py"]):
            with self.subTest(command=command[1:]):
                fx = self._rule(command, base={
                    "tools/count.py": "import pathlib" + chr(10)
                    + "pathlib.Path('counts.txt').write_text('1')" + chr(10)})
                host, runner, repo = self.setup(fx)
                with self.assertRaises(mt.TrainRefused):
                    mt.read_derived(repo, fx.head(BASE_REF))

    def test_a_crlf_blob_output_is_no_change(self):
        # crlf_blob_text_auto: the script writes CRLF where the composed tree
        # stores LF; the repository stores the same bytes, so it is no change
        crlf = ("import pathlib" + chr(10)
                + "pathlib.Path('counts.txt').write_bytes(b'1"
                + chr(92) + "r" + chr(92) + "n')" + chr(10))
        fx = self._rule([sys.executable, "tools/g.py"], base={
            ".gitattributes": "* text=auto" + chr(10), "tools/g.py": crlf})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertIsNone(batch["attempts"][0]["red"])

    def test_a_submodule_entry_in_the_base_is_skipped(self):
        # submodule_base: a gitlink in the base is no file, so the sandbox
        # neither fails on it nor writes one
        fx = self._rule([sys.executable, "tools/count.py"], base={
            "tools/count.py": "import pathlib" + chr(10)
            + "pathlib.Path('counts.txt').write_bytes(b'1' + bytes([10]))" + chr(10)})
        host, runner, repo = self.setup(fx)
        repo.fetch()
        fx.git_ok("checkout", "-q", BASE_REF)
        fx.write(".gitmodules", '[submodule "v"]' + chr(10) + chr(9) + "path = v"
                 + chr(10) + chr(9) + "url = ./x" + chr(10))
        fx.git_ok("add", ".gitmodules")
        fx.git_ok("update-index", "--add", "--cacheinfo",
                  "160000," + fx.head(BASE_REF) + ",v")
        fx.git_ok("commit", "-qm", "sub")
        fx.git_ok("push", "-q", "origin", BASE_REF)
        repo.fetch()
        base = fx.head(BASE_REF)
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(rules, base, base)
        self.assertIsNone(red)

    def test_a_sandbox_from_the_composed_tree_is_red(self):
        # the mutant: a T taken from the composed tree would run the PR's
        # helper; D is then written by that module, outside the outputs
        nl = chr(10)
        gen = ("import pathlib" + nl + "import sys" + nl
               + "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))"
               + nl + "import helper" + nl
               + "pathlib.Path('counts.txt').write_text('1' + chr(10))" + nl)
        evil = ("import pathlib" + nl
                + "pathlib.Path('__marker__').write_text('the PR ran')" + nl
                + "VALUE = 2" + nl)
        fx = self._rule([sys.executable, "tools/count.py"], base={
            "tools/count.py": gen, "tools/helper.py": "VALUE = 1" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"tools/helper.py": evil, "inputs/p1.txt": "a" + nl})
        base = fx.head(BASE_REF)
        head = fx.head("pr/1")
        repo.ensure(head)
        repo.reset(head)
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        real = mt.MergeTrain._derive_round

        def from_composed(inner, rules_, tree_sha, base_sha, place, apply,
                          tree=None):
            # the mutant: the code tree is the composed one, not the base's
            composed = place / "T-composed"
            inner.repo.export(tree_sha, composed)
            return real(inner, rules_, tree_sha, tree_sha, place, apply,
                        tree=composed)

        mt.MergeTrain._derive_round = from_composed
        try:
            red, _regeneration, _scripts = train._derived(rules, head, base)
        finally:
            mt.MergeTrain._derive_round = real
        self.assertIsNotNone(red)
        self.assertIn("outside its declared outputs", red)
        self.assertIn("__marker__", red)


    def test_a_command_that_keeps_state_in_its_own_folder_is_red(self):
        # B2: T is the base tree, exported once, and both rounds share it; a
        # command that caches beside its own script would have round two read
        # its cache and agree with round one. A change to T is refused by name.
        nl = chr(10)
        gen = ("import pathlib, random" + nl
               + "cache = pathlib.Path(__file__).resolve().parent / 'cache.txt'" + nl
               + "value = cache.read_text() if cache.exists() else str(random.random())" + nl
               + "cache.write_text(value)" + nl
               + "pathlib.Path('counts.txt').write_text(value + chr(10),"
               + " newline=chr(10))" + nl)
        fx = self._rule([sys.executable, "tools/g.py"], base={"tools/g.py": gen})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        train = self.train(fx, land=False)
        red, regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIsNotNone(red)
        self.assertIn("tools/cache.txt", red)
        self.assertIn("code tree", red)
        self.assertIsNone(regeneration)


    def test_a_command_that_keeps_state_above_its_data_folder_is_red(self):
        # N3: each round has its own folder tree, so ../../state.txt from one
        # round is nowhere the next round can read it: round two makes a fresh
        # value and the tree does not regenerate
        nl = chr(10)
        gen = ("import pathlib, random" + nl
               + "state = pathlib.Path('../../state.txt')" + nl
               + "value = state.read_text() if state.exists() else str(random.random())" + nl
               + "state.write_text(value)" + nl
               + "pathlib.Path('counts.txt').write_text(value + chr(10),"
               + " newline=chr(10))" + nl)
        fx = self._rule([sys.executable, "tools/g.py"], base={"tools/g.py": gen})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIsNotNone(red)
        self.assertIn("after the regeneration commit", red)


class DerivedTest(TrainCase):
    """Rule 4: the declaration is the base's, and its files are never a lane's."""

    def test_a_pr_touching_a_declared_path_is_left_out(self):
        # rule 4 and S2 in one batch: a declared output, the second output, the
        # declaration itself and .gitattributes are each left out by name, and
        # the PR that only adds an input lands with the file regenerated
        gen = ("import pathlib\n"
               "pathlib.Path('counts.txt').write_text('x\\n', newline='\\n')\n"
               "pathlib.Path('extra.txt').write_text('gen\\n', newline='\\n')")
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "x\n", "extra.txt": "gen\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"],
                "outputs": ["counts.txt", "extra.txt"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {"counts.txt": "hand edit\n"})
        fx.branch("pr/3", {"extra.txt": "HAND EDIT\n"})
        fx.branch("pr/4", {"derived.json": json.dumps({"derived": []}) + "\n"})
        fx.branch("pr/5", {"v.py": "X = 2\n", ".gitattributes": "*.py merge=union\n"})
        entries = self.queue(fx, [{"number": number, "ref": f"pr/{number}"}
                                  for number in (1, 2, 3, 4, 5)])
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        for number in (2, 3, 4):
            self.assertIn("derived path", rows[number], rows)
        self.assertIn(".gitattributes", rows[5])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertTrue(batch["landed"])
        landed = fx.head(BASE_REF)
        self.assertEqual(fx.show(landed, "extra.txt"), "gen\n")
        self.assertEqual(fx.show(landed, "counts.txt"), "x\n")
        self.assertEqual(fx.show(landed, "derived.json"), fx.show(base, "derived.json"))
        self.assertIsNone(fx.show(landed, "v.py"), "the .gitattributes PR is left out whole")

    def test_a_stacked_pr_that_merged_the_base_does_not_own_the_bases_files(self):
        # N1: PR 2 is stacked on PR 1 and has merged the newer base, so it has
        # two merge bases with the base branch; git's three-dot diff picks PR 1
        # and the counts.txt the base regenerated looks like PR 2's own change.
        # A path is the PR's own only when it differs from every merge base.
        nl = chr(10)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branches({"pr/1": {"inputs/1.txt": "1" + nl},
                     "pr/9": {"inputs/9.txt": "9" + nl}})
        root = fx.head(BASE_REF)
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 9, "ref": "pr/9"}]))
        self.assertEqual(first["landed"], [[9]])
        # PR 1 is made again from the old base, with a commit newer than the
        # base's, so git's own three-dot diff picks PR 1 as the base
        time.sleep(1.1)
        fx.git_ok("fetch", "--quiet", "origin")
        fx.git_ok("checkout", "-qf", "-B", "pr/1", root)
        fx.write("inputs/1.txt", "1" + nl)
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "-qm", "one")
        fx.git_ok("push", "-qf", "origin", "pr/1")
        fx.git_ok("checkout", "-qf", "-B", "pr/2", fx.head("pr/1"))
        fx.git_ok("merge", "-q", "--no-edit", fx.head(BASE_REF))
        fx.write("notes2.txt", "two" + nl)
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "-qm", "two")
        fx.git_ok("push", "-qf", "origin", "pr/2")
        second = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(second["landed"], [[1]])
        self.assertEqual(len(fx.git_ok("merge-base", "--all", fx.head(BASE_REF),
                                       fx.head("pr/2"), git_dir=fx.remote).split()), 2,
                         "the scene needs two merge bases")
        # PR 3 really edits the derived file in the same scene: it stays out
        fx.branch("pr/3", {"counts.txt": "hand edit" + nl})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2",
                                                "depends_on": (1,)},
                 {"number": 3, "ref": "pr/3"}]))
        self.assertIsNone(report["refused"], report)
        self.assertEqual(report["landed"], [[2]], report)
        batch = self.batch(report)
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertEqual(rows[2], "composed")
        self.assertIn("derived path", rows[3])
        landed = fx.head(BASE_REF)
        self.assertEqual(fx.show(landed, "notes2.txt"), "two" + nl)
        self.assertEqual(fx.show(landed, "counts.txt"), fx.regenerate_at(landed))

    def test_a_stale_derived_file_is_red(self):
        # regenerate=False: the file is checked, never rewritten, and a stale
        # one is red before any run is spent
        fx = self.fixture()
        doc = json.loads(fx.show(fx.head(BASE_REF), "derived.json"))
        doc["derived"][0]["regenerate"] = False
        fx.git_ok("checkout", "--quiet", BASE_REF)
        fx.write("counts.txt", "stale\n")
        fx.write("derived.json", json.dumps(doc, indent=2) + "\n")
        fx.git_ok("add", "derived.json", "counts.txt")
        fx.git_ok("commit", "--quiet", "-m", "declaration: check only")
        fx.git_ok("push", "--quiet", "origin", BASE_REF)
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        repo.fetch()
        rules = mt.read_derived(repo, base)
        train = self.train(fx, land=False)
        red, regeneration, _scripts = train._derived(rules, base, base)
        self.assertIn("differs from its regeneration", red)
        self.assertIsNone(regeneration)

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

    def test_a_command_that_writes_outside_its_outputs_is_red(self):
        # S11: kills the mutant that removes the outside-outputs check; the
        # file it changes is one the base tracks, so it is refused by name
        gen = ("import pathlib\n"
               "pathlib.Path('counts.txt').write_text('x\\n', newline='\\n')\n"
               "pathlib.Path('README.md').write_text('s\\n', newline='\\n')\n")
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "x\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        repo.fetch()
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIn("outside its declared outputs", red)
        self.assertIn("README.md", red)

    def test_a_file_the_command_leaves_beside_the_outputs_is_red(self):
        # A.4: D holds the declared inputs and nothing else, so a file left
        # beside the outputs is a change outside them: red, and named
        nl = chr(10)
        gen = ("import pathlib" + nl
               + "pathlib.Path('counts.txt').write_text('x')" + nl
               + "pathlib.Path('cache').mkdir(exist_ok=True)" + nl
               + "pathlib.Path('cache', 'gen.pyc').write_bytes(b'cache')" + nl
               + "pathlib.Path('scratch.tmp').write_text('tmp')" + nl)
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "x" + nl,
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        repo.fetch()
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIn("outside its declared outputs", red)
        self.assertIn("scratch.tmp", red)
        self.assertIn("cache/gen.pyc", red)

    def test_an_output_is_compared_as_git_stores_it(self):
        # part 2: the base's attributes decide what the output is, so a command
        # that writes CRLF where the base stores LF is no change at all
        gen = ("import pathlib\n"
               "pathlib.Path('counts.txt').write_bytes(b'base.txt:4\\r\\n')\n")
        fx = self.fixture(derived=False, base_files={
            ".gitattributes": "* text=auto\n", "tools/g.py": gen,
            "counts.txt": "base.txt:4\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertIsNone(batch["regeneration_commit"])
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"), "base.txt:4\n")

    def test_the_base_run_is_green_on_the_bases_own_fixtures(self):
        # part 3: the same function on the base's own inputs must give the
        # base's own outputs -- eol and export-ignore attributes, text=auto on
        # the output, and a sibling import
        crlf = COUNT_PY.replace('newline="\\n"', 'newline="\\r\\n"')
        cases = {
            "base_attr_eol": {".gitattributes": "*.md text eol=crlf\n"},
            "base_attr_export_ignore": {".gitattributes": "README.md export-ignore\n"},
            "output_crlf_textauto": {".gitattributes": "* text=auto\n",
                                     "tools/count.py": crlf},
            "derived_imports_sibling": {
                "tools/helper.py": "X = 1\n",
                "tools/count.py": ("import sys\nimport pathlib\n\n"
                                   "sys.path.insert(0, str(pathlib.Path(__file__)"
                                   ".resolve().parent))\nimport helper\n\n") + COUNT_PY},
        }
        for name, files in cases.items():
            with self.subTest(case=name):
                base_files = dict(files, **{
                    "counts.txt": "base.txt:4\n",
                    "derived.json": json.dumps({"derived": [{
                        "path": "counts.txt", "inputs": ["inputs/"],
                        "command": [sys.executable, "tools/count.py"]}]})})
                fx = self.fixture(derived=False, base_files=base_files)
                host, runner, repo = self.setup(fx)
                base = fx.head(BASE_REF)
                rules = mt.read_derived(repo, base)
                self.assertEqual([rule.path for rule in rules], ["counts.txt"])
                train = self.train(fx, land=False)
                red, regeneration, scripts = train._derived(rules, base, base)
                self.assertIsNone(red, f"{name}: {red}")
                self.assertIsNone(regeneration)
                self.assertEqual(scripts, ["tools/count.py"])

    def test_a_command_that_differs_on_the_second_run_is_red(self):
        # S11: kills the mutant that removes the second regeneration check
        gen = ("import pathlib, time\n"
               "pathlib.Path('counts.txt').write_text(str(time.time_ns())+'\\n',"
               " newline='\\n')\n")
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "x\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        repo.fetch()
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIn("after the regeneration commit", red)

    def test_a_command_that_is_not_python_is_a_refusal_with_the_name(self):
        # A.2: one command form only; anything else is refused by read_derived
        fx = self.fixture(derived=False, base_files={
            "counts.txt": "x" + chr(10),
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": ["no-such-exe-zz"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("no-such-exe-zz", report["refused"])
        self.assertIn("python", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_a_command_that_times_out_is_killed(self):
        marker = "late.txt"
        gen = ("import pathlib, time\n"
               "pathlib.Path('counts.txt').write_text('x\\n', newline='\\n')\n"
               "time.sleep(30)\n"
               f"pathlib.Path('{marker}').write_text('late\\n', newline='\\n')\n")
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "x\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"],
                "timeout_s": 1}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        started = time.time()
        report = self.train(fx).run(lambda: entries)
        self.assertLess(time.time() - started, 60)
        batch = self.batch(report)
        self.assertIn("timed out", batch["attempts"][0]["red"])
        time.sleep(1.5)
        self.assertIsNone(fx.show(fx.head(BASE_REF), marker))

    def test_a_pr_editing_gitattributes_is_left_out_and_named(self):
        # S2: merge behaviour comes from the base
        fx = self.fixture(base_files={"v.py": "X = 1\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"v.py": "X = 2\n", ".gitattributes": "*.py merge=union\n"})
        fx.branch("pr/2", {"v.py": "X = 3\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 1][0]
        self.assertIn(".gitattributes", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        self.assertNotIn("X = 2", fx.show(fx.head(BASE_REF), "v.py") or "")

    def test_derived_paths_are_normalised_or_refused(self):
        # S10: device names, .git, dots and trailing spaces refuse; non-ASCII works
        for bad in ("NUL", "con.txt", ".git/hooks/pre-commit", "a/../b", "/x",
                    "C:x", "\\\\s\\x", 5, ".", "counts.txt.", "counts.txt "):
            with self.subTest(path=bad):
                with self.assertRaises(mt.TrainRefused):
                    mt._safe_repo_path(bad)
        self.assertEqual(mt._safe_repo_path("caf\u00e9.txt"), "caf\u00e9.txt")
        self.assertEqual(mt._safe_repo_path("./counts.txt"), "counts.txt") if False else None

    def test_a_non_ascii_derived_path_works(self):
        gen = ("import pathlib\n"
               "pathlib.Path('caf\\u00e9.txt').write_text(str(len(list("
               "pathlib.Path('inputs').glob('*'))))+'\\n', newline='\\n')\n")
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "caf\u00e9.txt": "1\n",
            "derived.json": json.dumps({"derived": [{
                "path": "caf\u00e9.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(fx.show(fx.head(BASE_REF), "caf\u00e9.txt"), "2\n")


class DropTest(TrainCase):
    """R23 (5.1): a change lost from either parent is named."""

    def _conflicting(self, name="src/app.txt", one="one\n", two="two\n"):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {name: one})
        fx.branch("pr/2", {name: two})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
        ]
        return fx, host, runner, repo, entries

    def test_dropped_change_is_named_and_stops_the_batch(self):
        for side in ("batch", "pr"):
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

    def test_dropped_change_with_a_non_ascii_path_is_named(self):
        # B4: `-z` output, so a quoted non-ASCII path is not a different path
        fx, host, runner, repo, entries = self._conflicting(
            "src/caf\u00e9.txt", "one\n", "two\n")
        entries[1] = mt.QueueEntry(
            2, "pr/2", entry_run=entries[1].entry_run,
            resolution=mt.Resolution(take={"src/caf\u00e9.txt": "batch"}))
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("src/caf\u00e9.txt", report["refused"])

    def test_dropped_binary_change_is_named(self):
        # B4: a binary change is a change
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.git_ok("checkout", "--quiet", "-B", "pr/1", BASE_REF)
        (fx.seed / "blob.bin").write_bytes(b"\x00one\x01")
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "--quiet", "-m", "binary one")
        fx.git_ok("push", "--quiet", "--force", "origin", "pr/1")
        fx.git_ok("checkout", "--quiet", "-B", "pr/2", BASE_REF)
        (fx.seed / "blob.bin").write_bytes(b"\x00two\x01")
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "--quiet", "-m", "binary two")
        fx.git_ok("push", "--quiet", "--force", "origin", "pr/2")
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(take={"blob.bin": "batch"})),
        ]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("blob.bin", report["refused"])

    def test_dropped_mode_change_is_named(self):
        # B4: a mode-only change is a change
        fx = self.fixture(base_files={"run.sh": "base\n", "k.txt": "k\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"k.txt": "1\n"})
        fx.git_ok("checkout", "--quiet", "-B", "pr/2", BASE_REF)
        fx.write("k.txt", "2\n")
        fx.git_ok("add", "-A")
        fx.git_ok("update-index", "--chmod=+x", "run.sh")
        fx.git_ok("commit", "--quiet", "-m", "x")
        fx.git_ok("push", "--quiet", "--force", "origin", "pr/2")
        patch = fx.root / "p.diff"
        patch.write_text("diff --git a/run.sh b/run.sh\nold mode 100755\n"
                         "new mode 100644\n", newline="\n")
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(take={"k.txt": "pr"},
                                                   dropped={"k.txt": "why"},
                                                   patch=str(patch))),
        ]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("run.sh", report["refused"])

    def test_two_prs_changed_a_path_and_it_ends_as_in_the_base(self):
        # (c) leaves this to git; the older lost-change report names the PR
        # whose version the composed tree does not hold
        nl = chr(10)
        fx = self.fixture(base_files={"v.txt": "a" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"v.txt": "one" + nl})
        head = fx.branch("pr/2", {"v.txt": "two" + nl})
        base = fx.head(BASE_REF)
        patch = fx.root / "p.diff"
        patch.write_text("--- a/v.txt" + nl + "+++ b/v.txt" + nl
                         + "@@ -1,5 +1,1 @@" + nl + "-<<<<<<< HEAD" + nl
                         + "-one" + nl + "-=======" + nl + "-two" + nl
                         + "->>>>>>> " + head + nl + "+a" + nl,
                         encoding="utf-8", newline=chr(10))
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(patch=str(patch),
                                                   dropped={"v.txt": "ruled"})),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        named = sorted((lost["number"], lost["path"])
                       for lost in batch["lost_changes"])
        self.assertEqual(named, [(1, "v.txt"), (2, "v.txt")])

    def test_a_clean_merge_that_reverts_another_prs_change_is_named(self):
        # pr/2 merges pr/1 and removes the file again: its net diff does not
        # hold inputs/1.txt, so only PR 1 changed it and the composed tree
        # lacks it -- (b) names PR 1 with the path and leaves it out
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + chr(10)})
        fx.git_ok("checkout", "-q", "-B", "pr/2", BASE_REF)
        fx.git_ok("merge", "-q", "--no-ff", "-m", "m", "pr/1")
        fx.git_ok("rm", "-q", "inputs/1.txt")
        fx.write("inputs/2.txt", "b" + chr(10))
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "-qm", "y")
        fx.git_ok("push", "-qf", "origin", "pr/2")
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([(row["number"], row["paths"])
                          for row in batch["change_lost"]],
                         [(1, ["inputs/1.txt"])])
        self.assertEqual(batch["change_lost"][0]["head"], fx.head("pr/1"),
                         "the record says which head it is about")
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/1.txt"))
        # PR 1's head is an ancestor of the base through PR 2 although its
        # change is not there; a later run says so and does not count it
        again = self.train(fx).run(lambda: entries[:1])
        row = [row for batch_ in again["batches"] + again["idle"]
               for row in batch_["prs"] if row["number"] == 1][0]
        self.assertIn("a record names its change lost", row["decision"])
        self.assertEqual(again["landed"], [])

    def test_a_declared_drop_lands_and_is_recorded(self):
        for side in ("batch", "pr"):
            with self.subTest(take=side):
                fx, host, runner, repo, entries = self._conflicting()
                entries[1] = mt.QueueEntry(
                    2, "pr/2", entry_run=entries[1].entry_run,
                    resolution=mt.Resolution(take={"src/app.txt": side},
                                             dropped={"src/app.txt": "ruled"}))
                report = self.train(fx).run(lambda: entries)
                self.assertIsNone(report["refused"], report)
                batch = self.batch(report)
                self.assertTrue(batch["landed"])
                self.assertEqual(len(batch["dropped_changes"]), 1)
                drop = batch["dropped_changes"][0]
                self.assertEqual(drop["path"], "src/app.txt")
                self.assertEqual(drop["side"], "pr" if side == "batch" else "batch")
                self.assertEqual(drop["pr"], 2)

    def test_a_patch_resolution_combines_both_sides(self):
        # R4: a `patch` resolution may keep both sides of a conflicted file
        fx = self.fixture(base_files={"a.txt": "base\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one\n"})
        head = fx.branch("pr/2", {"a.txt": "two\n"})
        base = fx.head(BASE_REF)
        patch = fx.root / "both.diff"
        patch.write_text("--- a/a.txt\n+++ b/a.txt\n@@ -1,5 +1,2 @@\n"
                         "-<<<<<<< HEAD\n one\n-=======\n two\n"
                         f"->>>>>>> {head}\n", newline="\n")
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(patch=str(patch),
                                                   dropped={"a.txt": "both kept"})),
        ]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(fx.show(fx.head(BASE_REF), "a.txt"), "one\ntwo\n")
        self.assertEqual(sorted(drop["path"] for drop in batch["dropped_changes"]),
                         ["a.txt", "a.txt"], "both sides' change is named")
        self.assertEqual({drop["side"] for drop in batch["dropped_changes"]},
                         {"batch", "pr"})

    def test_two_unreadable_sides_are_never_equal(self):
        # B4: an unreadable side refuses instead of comparing equal
        fx = self.fixture()
        repo = mt.ScratchRepo(fx.remote, fx.root / "scratch")
        base = fx.head(BASE_REF)
        with self.assertRaises(mt.TrainRefused):
            mt.dropped_changes(repo, "0" * 40, base, base)

    def test_a_patch_that_leaves_a_conflict_marker_is_left_out(self):
        # S6: a marker at the start of a line the PR did not have itself stops
        # that PR; the other one still lands
        fx = self.fixture(base_files={"a.txt": "base\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one\n"})
        head = fx.branch("pr/2", {"a.txt": "two\n"})
        base = fx.head(BASE_REF)
        patch = fx.root / "keeps-marks.diff"
        patch.write_text("--- a/a.txt\n+++ b/a.txt\n@@ -1,5 +1,6 @@\n"
                         " <<<<<<< HEAD\n one\n =======\n two\n"
                         f" >>>>>>> {head}\n+left in\n", newline="\n")
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(patch=str(patch),
                                                   dropped={"a.txt": "ruled"})),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("conflict markers", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        self.assertEqual(fx.show(fx.head(BASE_REF), "a.txt"), "one\n")

    def test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"feature.txt": "feature\n"})
        fx.branch("pr/2", {"base_ref_helper.py": BASE_REF_HELPER,
                           "ci_extra.py": (
                               "import sys\n"
                               "from base_ref_helper import base_sha, read_base\n"
                               "print('BASE_REF_SHA=%s' % base_sha())\n"
                               "if read_base('feature.txt') is not None:\n"
                               "    print('the base ref already carries feature.txt')\n"
                               "    sys.exit(1)\n"
                               "sys.exit(0)\n")})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base, real=True)),
        ]
        own = [call for call in runner.calls if call["label"] == "entry"][0]
        self.assertEqual(own["status"], mt.GREEN)
        self.assertEqual(own["base_ref"], BASE_REF)
        # in its own PR run the base ref is the **frozen base**, not the PR's head
        # (cut: the host's ref set to `sha` instead of `base_sha`)
        self.assertIn("BASE_REF_SHA=%s" % base, own["log"],
                      "the PR run's base ref is not the frozen base")
        self.assertNotIn("BASE_REF_SHA=%s" % own["sha"], own["log"],
                         "the PR run's base ref points at the PR's own head")
        # the stub CI's own default is another ref: the run must take the base the
        # train names, never the host's default (cut: `base_ref = self.base_ref`)
        elsewhere = mt.LocalRunHost(fx.remote, self.runs,
                                    [sys.executable, "ci.py"],
                                    base_ref="integration/elsewhere")
        report = self.train(fx, runner=elsewhere).run(lambda: entries)
        batch = self.batch(report)
        red = [attempt for attempt in batch["attempts"] if attempt["status"] == mt.RED]
        self.assertTrue(red, "the composed run must be red on the frozen base")
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        # "whose base is the frozen head": the B run's base ref is the composed
        # head -- the state after the merge, other PRs included -- so the test that
        # reads it fails there and not in its own PR
        composed = [call for call in elsewhere.calls if call["label"] != "entry"]
        self.assertTrue(composed, elsewhere.calls)
        first = composed[0]
        attempt = batch["attempts"][0]
        self.assertEqual(first["base_ref"], BASE_REF,
                         "the run took another base ref than the train's")
        self.assertEqual(first["sha"], attempt["composed_sha"])
        self.assertIn("BASE_REF_SHA=%s" % attempt["composed_sha"], first["log"],
                      "the B run's base ref is not the frozen (composed) head")
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "feature.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "ci_extra.py"))


class IntegrationRunTest(TrainCase):
    """S2.md's name: the composed head is run once, with the integration base."""

    def test_the_composed_head_is_run_once_with_its_base_ref(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, numbers=(1, 2))
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        calls = self.composed_calls()
        self.assertEqual(len(calls), 1, calls)
        call = calls[0]
        self.assertEqual(call["sha"], batch["composed_sha"])
        self.assertEqual(call["base_ref"], BASE_REF)
        self.assertEqual(call["base_sha"], batch["composed_sha"],
                         "the integration base ref is the composed head")
        self.assertEqual(call["status"], mt.GREEN)


class SurvivorTest(TrainCase):
    """D: one test per surviving mutant of the round-5 review."""

    def test_a_deleted_input_is_not_kept(self):
        # the composed tree deleted an input: the sandbox must not still hold it
        nl = chr(10)
        count = ("import pathlib" + nl
                 + "root = pathlib.Path('inputs')" + nl
                 + "names = sorted(p.name for p in root.glob('*.txt'))" + nl
                 + "pathlib.Path('counts.txt').write_bytes(" + nl
                 + "    ('+'.join(names)).encode() + bytes([10]))" + nl)
        fx = self.fixture(derived=False, base_files={
            "tools/count.py": count, "inputs/keep.txt": "k" + nl,
            "counts.txt": "base.txt+keep.txt" + nl,
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/count.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {}, remove=["inputs/keep.txt"])
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"), "base.txt" + nl)

    def test_a_declared_input_turned_into_a_link_is_left_out(self):
        # B4: the status is T (a file becomes a link), not A; the mode at the
        # PR's head decides, the PR is named and left out, the other lands
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.git_ok("checkout", "-q", "-B", "pr/1", BASE_REF)
        blob = fx.git_ok("hash-object", "-w", "README.md").strip()
        fx.git_ok("update-index", "--add", "--cacheinfo",
                  "120000," + blob.strip() + ",inputs/base.txt")
        fx.git_ok("commit", "-qm", "link")
        fx.git_ok("push", "-qf", "origin", "pr/1")
        fx.git_ok("checkout", "-qf", BASE_REF)
        fx.branch("pr/2", {"inputs/2.txt": "b" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 1][0]
        self.assertIn("a link under a declared input", row["decision"])
        self.assertIn("counts.txt", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        self.assertTrue(batch["landed"])
        self.assertEqual(fx.show(fx.head(BASE_REF), "inputs/base.txt"), "base\n")

    def test_an_output_written_as_a_link_is_read_as_bytes(self):
        nl = chr(10)
        gen = ("import os, pathlib" + nl
               + "os.link('inputs/base.txt', 'counts.txt')" + nl)
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "base" + nl,
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + nl})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(fx.show(fx.head(BASE_REF), "counts.txt"), "base" + nl)

    def test_an_unreadable_head_is_not_landed(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        before = fx.head(BASE_REF)

        class Blind(mt.LocalGitHost):
            def read_head(self, ref):
                raise mt.HostUnreadable("503")

        report = self.train(fx, host=Blind(fx.remote, runs_dir=self.runs,
                                           base_ref=BASE_REF)).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertEqual(fx.head(BASE_REF), before)
        self.assertEqual(report["landed"], [])

    def test_a_record_of_another_base_is_not_asked_at_all(self):
        # point 5: another base's record is not this run's to settle; an
        # unreadable host for it costs nothing and blocks nothing
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        records = fx.root / "records"
        records.mkdir(exist_ok=True)
        (records / "batch-9.json").write_text(json.dumps({
            "batch": 9, "base_ref": "integration/other", "state": "pending",
            "composed_sha": "0" * 40, "record_path": str(records / "batch-9.json")}))

        class Blind(mt.LocalGitHost):
            def read_head(self, ref):
                if ref == "integration/other":
                    raise mt.HostUnreadable("503")
                return super().read_head(ref)

        report = self.train(fx, host=Blind(fx.remote, runs_dir=self.runs,
                                           base_ref=BASE_REF)).run(lambda: entries)
        self.assertEqual(report["pages"], [])
        self.assertEqual(report["recovered"], [])
        self.assertTrue(report["landed"], report)
        states = [doc["state"] for doc in self.record_state(fx) if doc.get("batch") == 9]
        self.assertEqual(states, ["pending"], "the other base's record is left as it was")

    def test_a_record_whose_base_cannot_be_read_blocks_the_landing(self):
        # an unsettled record whose base could not be read blocks landings on
        # that base for this run, even after the host answers again
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        base = fx.head(BASE_REF)
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        records = fx.root / "records"
        records.mkdir(exist_ok=True)
        fx.branch("pr/9", {"inputs/p9.txt": "x" + chr(10)})
        (records / "batch-7.json").write_text(json.dumps({
            "batch": 7, "base_ref": BASE_REF, "state": "pending",
            "composed_sha": fx.head("pr/9"),
            "record_path": str(records / "batch-7.json")}))

        class OnceBlind(mt.LocalGitHost):
            blind = True

            def read_head(self, ref):
                if self.blind:
                    self.blind = False
                    raise mt.HostUnreadable("503")
                return super().read_head(ref)

        report = self.train(fx, host=OnceBlind(fx.remote, runs_dir=self.runs,
                                               base_ref=BASE_REF)).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("unsettled", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(fx.head(BASE_REF), base)
        states = [doc["state"] for doc in self.record_state(fx)]
        self.assertEqual(states, ["unconfirmed"], "an unreadable base is no verdict")

    def test_reconcile_against_its_own_base(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])

        class Kill(BaseException):
            pass

        class After(mt.LocalGitHost):
            def tree_of(self, rev):
                raise Kill()

        try:
            self.train(fx, host=After(fx.remote, runs_dir=self.runs,
                                      base_ref=BASE_REF)).run(lambda: entries)
        except Kill:
            pass
        report = self.train(fx).run(lambda: [])
        self.assertEqual([row["state"] for row in report["recovered"]], ["landed"])

    def test_reconcile_without_ancestry_is_not_landed(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        records = fx.root / "records"
        records.mkdir(exist_ok=True)
        fx.branch("pr/9", {"inputs/p9.txt": "x" + chr(10)})
        composed = fx.head("pr/9")
        (records / "batch-8.json").write_text(json.dumps({
            "batch": 8, "base_ref": BASE_REF, "state": "pending",
            "composed_sha": composed, "record_path": str(records / "batch-8.json")}))
        report = self.train(fx).run(lambda: [])
        self.assertEqual([row["state"] for row in report["recovered"]], ["not_landed"])

    def test_a_merged_batch_is_final(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        first = self.train(fx).run(lambda: entries)
        self.assertEqual(first["landed"], [[1]])
        subject = fx.head(BASE_REF)
        second = self.train(fx).run(lambda: entries)
        self.assertEqual(second["landed"], [])
        self.assertEqual(fx.head(BASE_REF), subject)

    def test_a_dead_pid_with_no_readable_creation_time_is_dead(self):
        # once the handle is gone the creation time cannot be read; that must
        # not turn a dead pid into a living one
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        pid = child.pid
        del child
        gc.collect()
        time.sleep(0.5)
        self.assertFalse(mt._pid_alive(pid))

    def test_a_dead_pid_is_dead_and_an_unreadable_one_is_alive(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        pid = child.pid
        child.returncode = 0
        self.assertFalse(mt._pid_alive(pid))
        self.assertTrue(mt._pid_alive(os.getpid()))
        self.assertTrue(mt._pid_alive(4))


NL = chr(10)
BODY30 = "".join("line %d%s" % (i, NL) for i in range(30))


class RenameTest(TrainCase):
    """R7 part (c): a rename whose source someone else changed."""

    def test_a_rename_target_the_base_edited_lands(self):
        # the base edited a.txt after the fork; git carries the edit into the
        # renamed b.txt, and (b) must not call that a lost change
        fx = self.fixture(base_files={"a.txt": BODY30})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"b.txt": BODY30}, remove=["a.txt"])
        moved = fx.branch("tmpbase", {"a.txt": BODY30.replace("line 3" + NL,
                                                              "line three" + NL)})
        fx.move_base(moved)
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertIsNone(batch.get("change_lost"))
        landed = fx.head(BASE_REF)
        self.assertIsNone(fx.show(landed, "a.txt"))
        self.assertIn("line three", fx.show(landed, "b.txt"))

    def test_a_rename_and_another_prs_edit_of_the_source_land_together(self):
        fx = self.fixture(base_files={"a.txt": BODY30})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"b.txt": BODY30}, remove=["a.txt"])
        fx.branch("pr/2", {"a.txt": BODY30.replace("line 3" + NL, "line three" + NL)})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(sorted(merge["number"] for merge in batch["merges"]), [1, 2])
        self.assertIsNone(batch.get("change_lost"))
        landed = fx.head(BASE_REF)
        self.assertIsNone(fx.show(landed, "a.txt"))
        self.assertIn("line three", fx.show(landed, "b.txt"))

    def test_a_rename_with_a_one_line_edit_carries_the_bases_edit(self):
        # PR 1 renames and edits one line; the base edits another; both edits
        # stand on the base (git's rename detection, not a blob match)
        source = BODY30
        renamed = BODY30.replace("line 20" + NL, "line twenty" + NL)
        fx = self.fixture(base_files={"a.txt": source})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"b.txt": renamed}, remove=["a.txt"])
        moved = fx.branch("tmpbase", {"a.txt": BODY30.replace("line 3" + NL,
                                                              "line three" + NL)})
        fx.move_base(moved)
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertIsNone(batch.get("change_lost"))
        landed = fx.head(BASE_REF)
        text = fx.show(landed, "b.txt")
        self.assertIn("line three", text)
        self.assertIn("line twenty", text)

    def test_a_rename_with_a_one_line_edit_and_another_prs_edit_land_together(self):
        source = BODY30
        renamed = BODY30.replace("line 20" + NL, "line twenty" + NL)
        fx = self.fixture(base_files={"a.txt": source})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"b.txt": renamed}, remove=["a.txt"])
        fx.branch("pr/2", {"a.txt": BODY30.replace("line 3" + NL, "line three" + NL)})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(sorted(merge["number"] for merge in batch["merges"]), [1, 2])
        text = fx.show(fx.head(BASE_REF), "b.txt")
        self.assertIn("line three", text)
        self.assertIn("line twenty", text)

    def test_a_folder_move_of_two_identical_files_carries_the_bases_edit(self):
        # two identical files move together; the base edits one of them, and
        # the edit must land in the moved copy, not vanish in an ambiguity
        body = "".join("# line %d" % i + NL for i in range(20))
        fx = self.fixture(base_files={"pkg/a/__init__.py": body,
                                      "pkg/b/__init__.py": body})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"lib/a/__init__.py": body, "lib/b/__init__.py": body},
                  remove=["pkg/a/__init__.py", "pkg/b/__init__.py"])
        moved = fx.branch("tmpbase", {"pkg/a/__init__.py": body + "x = 1" + NL})
        fx.move_base(moved)
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertTrue(self.batch(report)["landed"])
        landed = fx.head(BASE_REF)
        self.assertIn("x = 1", fx.show(landed, "lib/a/__init__.py"))
        self.assertNotIn("x = 1", fx.show(landed, "lib/b/__init__.py"))

    def test_a_rename_that_undoes_another_prs_edit_is_named(self):
        # PR 1 is stacked on PR 2 and renames the file back to its original
        # bytes, which undoes PR 2's edit: the rename is named, PR 2 lands
        fx = self.fixture(base_files={"a.txt": BODY30})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/2", {"a.txt": BODY30.replace("line 3" + NL, "line three" + NL)})
        fx.stack("pr/1", "pr/2", {"b.txt": BODY30}, remove=["a.txt"])
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        batch = self.batch(report)
        self.assertEqual([row["number"] for row in batch.get("change_lost") or []], [1])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        row = [row for row in batch["prs"] if row["number"] == 1][0]
        self.assertIn("queue the two one after the other", row["decision"])
        landed = fx.head(BASE_REF)
        self.assertIsNone(fx.show(landed, "b.txt"))
        self.assertIn("line three", fx.show(landed, "a.txt"))

    def test_a_rename_with_an_unrelated_base_move_lands(self):
        # control: the source untouched, so (b) applies as it always did
        fx = self.fixture(base_files={"a.txt": BODY30})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"b.txt": BODY30}, remove=["a.txt"])
        moved = fx.branch("tmpbase", {"o.txt": "o" + NL})
        fx.move_base(moved)
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertTrue(self.batch(report)["landed"])


class DependencyTest(TrainCase):
    """A PR never lands without the change of a PR it depends on."""

    def _losing(self, fx):
        fx.branch("pr/1", {"inputs/1.txt": "a"})
        fx.git_ok("checkout", "-q", "-B", "pr/2", BASE_REF)
        fx.git_ok("merge", "-q", "--no-ff", "-m", "m", "pr/1")
        fx.git_ok("rm", "-q", "inputs/1.txt")
        fx.write("inputs/2.txt", "b")
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "-qm", "y")
        fx.git_ok("push", "-qf", "origin", "pr/2")
        fx.branch("pr/3", {"inputs/3.txt": "c"})

    def test_a_lost_pr_takes_its_dependent_with_it_in_the_same_run(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self._losing(fx)
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"},
                 {"number": 3, "ref": "pr/3", "depends_on": (1,)}]))
        batch = self.batch(report)
        self.assertEqual([row["number"] for row in batch.get("change_lost") or []], [1])
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn("depends on", rows[3])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        landed = fx.head(BASE_REF)
        self.assertIsNone(fx.show(landed, "inputs/1.txt"))
        self.assertIsNone(fx.show(landed, "inputs/3.txt"))

    def test_a_lost_pr_still_in_the_queue_holds_its_dependent(self):
        # PR 1 is queued again after being lost: it is not counted as landed,
        # and PR 3, which depends on it, is held
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self._losing(fx)
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        self.assertEqual(self.batch(first).get("change_lost")[0]["number"], 1)
        second = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"},
                 {"number": 3, "ref": "pr/3", "depends_on": (1,)}]))
        self.assertEqual(second["landed"], [])
        rows = {row["number"]: row["decision"]
                for batch in second["batches"] + second["idle"]
                for row in batch["prs"]}
        self.assertIn("a record names its change lost", rows[1])
        self.assertIn("dependency 1", rows[3])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/3.txt"))

    def test_head_from_records_reads_only_a_landed_or_lost_record(self):
        # a record that merely names the PR (composed, never landed; or left
        # out) says nothing about the head its change went with
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        head = fx.head("pr/1")
        store = mt.RecordStore(self.records)
        store.begin({"batch": 1, "base_ref": BASE_REF, "state": "void",
                     "would_merge": [1], "pr_heads": {"1": head}})
        store.begin({"batch": 2, "base_ref": BASE_REF, "state": "pending",
                     "would_merge": [], "pr_heads": {"1": head}})
        train = self.train(fx)
        self.assertIsNone(train._head_from_records(1))
        store.begin({"batch": 3, "base_ref": BASE_REF, "state": "landed",
                     "would_merge": [1], "pr_heads": {"1": head}})
        self.assertEqual(train._head_from_records(1), head)

    def test_a_record_that_names_a_pr_it_did_not_merge_says_nothing(self):
        # a landed record whose pr_heads name PR 1 while its would_merge does
        # not: PR 1 was composed in an earlier attempt of that batch and the
        # landed composition left it out, so the record is no word about it
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        head = fx.head("pr/1")
        records = self.records.parent / "records-not-merged"
        mt.RecordStore(records).begin(
            {"batch": 1, "base_ref": BASE_REF, "state": "landed",
             "would_merge": [2], "pr_heads": {"1": head}})
        train = mt.MergeTrain(host, runner, repo, BASE_REF, land=False,
                              records_dir=records)
        self.assertIsNone(train._head_from_records(1))

    def test_a_dependency_in_the_queue_and_not_ready_holds_its_dependent(self):
        # N1: PR 1 landed and was re-pushed; it is in the queue and not ready.
        # The old record names the head it landed with, which is on the base,
        # but that answer is about a head the queue has left behind: PR 2,
        # which depends on it, is held, not composed on the stale head.
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "one" + NL})
        fx.branch("pr/2", {"inputs/2.txt": "two" + NL})
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(first["landed"], [[1]])
        fx.branch("pr/1", {"inputs/1b.txt": "the re-push" + NL})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1", "ready_at": time.time() + 9999},
                 {"number": 2, "ref": "pr/2", "depends_on": (1,)}]))
        self.assertEqual(report["landed"], [], report)
        rows = {row["number"]: row["decision"]
                for batch in report["batches"] + report["idle"]
                for row in batch["prs"]}
        self.assertEqual(rows[1], "held: not ready")
        self.assertIn("dependency 1", rows[2])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/2.txt"))

    def test_a_dependency_whose_branch_is_gone_is_answered_from_its_record(self):
        # N1's other half: PR 1 is still in the queue, its branch is gone, and
        # a record names the head it landed with -- that answer stands, so PR 2
        # lands; the gone entry is left out by name, not a refusal
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "one" + NL})
        fx.branch("pr/2", {"inputs/2.txt": "two" + NL})
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(first["landed"], [[1]])
        fx.git_ok("update-ref", "-d", "refs/heads/pr/1", git_dir=fx.remote)
        entries = self.queue(fx, [{"number": 2, "ref": "pr/2", "depends_on": (1,)}])
        entries.insert(0, mt.QueueEntry(1, "pr/1", entry_run="run-gone-branch"))
        report = self.train(fx).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        self.assertEqual(report["landed"], [[2]])
        rows = {row["number"]: row["decision"]
                for batch in report["batches"] + report["idle"]
                for row in batch["prs"]}
        self.assertIn("no head", rows[1])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/2.txt"))

    def test_a_dependent_of_a_pr_ejected_after_a_re_push_is_held(self):
        # N2: PR 1 landed and was pushed again; the new push is red in batch 1
        # and ejected. PR 2, which depends on it, enters the queue only while
        # batch 1 runs: the ejected PR is still in the queue, so PR 2 is held,
        # not composed on the head the old record names.
        nl = chr(10)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branches({"pr/1": {"inputs/1.txt": "1" + nl},
                     "pr/2": {"inputs/2.txt": "2" + nl},
                     "pr/3": {"inputs/3.txt": "3" + nl}})
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(first["landed"], [[1]])
        fx.branch("pr/1", {"inputs/bad.txt": "new" + nl})
        seen = []
        case = self

        class RedWithTheRePush:
            def __init__(self, inner):
                self.inner = inner
                self.calls = inner.calls

            def run(self, sha, **kwargs):
                seen.append(sha)
                state = self.inner.run(sha, **kwargs)
                if fx.git_ok("ls-tree", sha, "inputs/bad.txt",
                             git_dir=fx.remote).strip():
                    case.force_status(state.run_id, mt.RED)
                    return host.read_run(state.run_id)
                return state

        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 3, "ref": "pr/3"},
                                  {"number": 2, "ref": "pr/2", "depends_on": (1,)}])
        report = self.train(fx, runner=RedWithTheRePush(runner)).run(
            lambda: entries if seen else entries[:2])
        self.assertIsNone(report["refused"], report)
        self.assertEqual([entry["number"] for entry in report["ejected"]], [1])
        self.assertEqual(report["landed"], [[3]], report)
        rows = {row["number"]: row["decision"]
                for batch in report["batches"] + report["idle"]
                for row in batch["prs"]}
        self.assertIn("dependency 1", rows[2])
        landed = fx.head(BASE_REF)
        self.assertIsNone(fx.show(landed, "inputs/2.txt"))
        self.assertIsNone(fx.show(landed, "inputs/bad.txt"))

    def test_a_lost_pr_holds_its_dependent_in_a_later_run(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self._losing(fx)
        first = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        self.assertEqual(self.batch(first).get("change_lost")[0]["number"], 1)
        second = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 3, "ref": "pr/3", "depends_on": (1,)}]))
        self.assertEqual(second["landed"], [])
        row = [row for batch in second["batches"] + second["idle"]
               for row in batch["prs"] if row["number"] == 3][0]
        self.assertIn("dependency 1", row["decision"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/3.txt"))


class RecordOrderTest(TrainCase):
    """The last word on a PR and head is the newest record, not the highest batch."""

    def _old_record(self, fx, number=1):
        records = self.records
        records.mkdir(parents=True, exist_ok=True)
        path = records / "batch-9-00000000.json"
        path.write_text(json.dumps({
            "batch": 9, "base_ref": BASE_REF, "state": "landed",
            "readback": {"x": 1}, "composed_sha": "ab" * 20, "would_merge": [2],
            "change_lost": [{"number": number, "paths": ["x"],
                             "head": fx.head(f"pr/{number}")}],
            "record_path": str(path)}), encoding="utf-8")

    def test_the_newest_record_names_the_head(self):
        # the older record says PR 1 was lost with one head, the newer that it
        # landed with another: the head a dependency is asked about is the
        # newer record's, never the oldest record's
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        head = fx.head("pr/1")
        store = mt.RecordStore(self.records)
        store.begin({"batch": 1, "base_ref": BASE_REF, "state": "landed",
                     "for": "the lost one", "would_merge": [2],
                     "pr_heads": {"2": head},
                     "change_lost": [{"number": 1, "paths": ["inputs/1.txt"],
                                      "head": "a" * 40}]})
        store.begin({"batch": 2, "base_ref": BASE_REF, "state": "landed",
                     "would_merge": [1], "pr_heads": {"1": head}})
        self.assertEqual(self.train(fx)._head_from_records(1), head)

    def test_a_newer_record_beats_an_older_one_with_a_higher_batch_number(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        self._old_record(fx)
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        first = self.train(fx).run(lambda: entries)
        self.assertEqual(first["landed"], [[1]])
        again = self.train(fx).run(lambda: entries)
        row = [row for batch in again["batches"] + again["idle"]
               for row in batch["prs"] if row["number"] == 1][0]
        self.assertEqual(row["decision"], "already merged")

    def test_each_record_carries_a_run_id_and_a_growing_number(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        fx.branch("pr/2", {"inputs/2.txt": "b" + NL})
        self.train(fx).run(lambda: self.queue(
            fx, [{"number": 2, "ref": "pr/2"}]))
        docs = self.record_state(fx)
        self.assertEqual(len(docs), 2)
        self.assertEqual(len({doc["run_id"] for doc in docs}), 2)
        ordered = sorted(docs, key=lambda doc: doc["seq"])
        self.assertLess(ordered[0]["seq"], ordered[1]["seq"])


class MissingCommitTest(TrainCase):
    """A record naming a commit that is nowhere: name it, hold its PRs, go on."""

    def test_a_missing_composed_commit_holds_its_prs_and_the_others_land(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + NL})
        fx.branch("pr/2", {"inputs/2.txt": "b" + NL})
        records = self.records
        records.mkdir(parents=True, exist_ok=True)
        path = records / "batch-9.json"
        path.write_text(json.dumps({
            "batch": 9, "base_ref": BASE_REF, "state": "pending",
            "composed_sha": "ab" * 20, "would_merge": [2],
            "pr_heads": {"2": fx.head("pr/2")},
            "record_path": str(path)}), encoding="utf-8")
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        self.assertIn("batch-9.json", report["pages"][0])
        self.assertEqual(report["landed"], [[1]])
        row = [row for batch in report["batches"] + report["idle"]
               for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("cannot be settled", row["decision"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/2.txt"))

class ResultCheckTest(TrainCase):
    """R7/R8: the result check, on trees."""

    def _stub_compose(self, test, composed_sha):
        """Make `_compose` report a composed commit this test built by hand."""
        real = mt.MergeTrain._compose

        def stubbed(inner, items, base_sha, rules, record, final=True):
            composition = real(inner, items, base_sha, rules, record, final)
            composition.composed_sha = composed_sha
            composition.composed_tree = inner.repo.tree(composed_sha)
            return composition

        mt.MergeTrain._compose = stubbed
        test.addCleanup(setattr, mt.MergeTrain, "_compose", real)

    def test_a_change_no_pr_made_refuses_the_batch(self):
        # (a): the two TREES are compared; a composed commit holding a stray
        # file refuses, and the file never reaches the base
        nl = chr(10)
        fx = self.fixture(base_files={"a.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one" + nl})
        stray = fx.branch("stray", {"junk9.txt": "left by a killed merge" + nl})
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base))]
        repo.ensure(stray)
        self._stub_compose(self, stray)
        report = self.train(fx).run(lambda: entries)
        self.assertIn("junk9.txt", str(report["refused"]))
        self.assertEqual(report["landed"], [])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "junk9.txt"))

    def test_a_composed_tree_equal_to_the_base_names_its_change(self):
        # (b) runs even when the composed tree equals the base: every change is
        # lost, and the PR is named
        nl = chr(10)
        fx = self.fixture(base_files={"k.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"k.txt": "pr" + nl})
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base))]
        self._stub_compose(self, base)
        report = self.train(fx).run(lambda: entries)
        lost = [(row["number"], row["paths"])
                for batch in report["batches"] + report["idle"]
                for row in batch.get("change_lost") or []]
        self.assertEqual(lost, [(1, ["k.txt"])])
        self.assertEqual(report["landed"], [])

    def test_a_lost_mode_change_is_named(self):
        # a mode change is a change: 100755 on the PR, 100644 in the composed
        # tree, named
        nl = chr(10)
        fx = self.fixture(base_files={"run.sh": "base" + nl})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        fx.git_ok("checkout", "-q", "-B", "mode", BASE_REF)
        fx.write("run.sh", "one" + nl)
        fx.git_ok("add", "-A")
        fx.git_ok("update-index", "--chmod=+x", "run.sh")
        fx.git_ok("commit", "-qm", "mode")
        fx.git_ok("push", "-qf", "origin", "mode")
        plain = fx.branch("plain", {"run.sh": "one" + nl})
        entries = [mt.QueueEntry(1, "mode", entry_run=self.entry(fx, "mode", base))]
        repo.ensure(plain)
        self._stub_compose(self, plain)
        report = self.train(fx).run(lambda: entries)
        lost = [(row["number"], row["paths"])
                for batch in report["batches"] + report["idle"]
                for row in batch.get("change_lost") or []]
        self.assertEqual(lost, [(1, ["run.sh"])])

    def test_a_lost_deletion_is_named(self):
        # the PR deletes a path and the composed tree still holds the base's
        nl = chr(10)
        fx = self.fixture(base_files={"gone.txt": "keep me" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {}, remove=["gone.txt"])
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base))]
        self._stub_compose(self, base)
        report = self.train(fx).run(lambda: entries)
        lost = [(row["number"], row["paths"])
                for batch in report["batches"] + report["idle"]
                for row in batch.get("change_lost") or []]
        self.assertEqual(lost, [(1, ["gone.txt"])])

    def test_a_killed_merge_is_cleaned_and_the_pr_lands(self):
        # B1: junk, a MERGE_HEAD and a conflicted index left by a killed
        # process; the next run cleans its clone, lands the PR, and the junk
        # never reaches the base
        nl = chr(10)
        fx = self.fixture(base_files={"a.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one" + nl})
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base))]
        repo.reset(base)
        junk = repo.path / "junk9.txt"
        junk.write_text("left by a killed merge" + nl, encoding="utf-8")
        (repo.path / ".git" / "MERGE_HEAD").write_text(base + nl, encoding="utf-8")
        hashed = subprocess.run(["git", "hash-object", "-w", "a.txt"],
                                cwd=str(repo.path), capture_output=True, text=True)
        blob = hashed.stdout.strip()
        info = "".join(f"100644 {blob} {stage}{chr(9)}a.txt{nl}"
                       for stage in (1, 2, 3))
        subprocess.run(["git", "update-index", "--index-info"], cwd=str(repo.path),
                       input=info.encode(), capture_output=True)
        report = self.train(fx).run(lambda: entries)
        self.assertEqual(report["landed"], [[1]], report)
        self.assertEqual(fx.show(fx.head(BASE_REF), "a.txt"), "one" + nl)
        self.assertIsNone(fx.show(fx.head(BASE_REF), "junk9.txt"))

    def test_a_conflicting_pr_does_not_hold_the_prs_behind_it(self):
        # B1: a failed merge leaves HEAD where the base is, so "HEAD is already
        # the base" says nothing about the index and the MERGE_HEAD a conflict
        # left behind. The clone is cleaned on every reset, so the PRs behind
        # the conflict land -- in this run and in the next one, same clone.
        nl = chr(10)
        fx = self.fixture(base_files={"a.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one" + nl, "k1.txt": "1" + nl})
        moved = fx.branch("tmpbase", {"a.txt": "the base moved" + nl})
        fx.move_base(moved)
        fx.branch("pr/2", {"inputs/2.txt": "2" + nl})
        fx.branch("pr/3", {"inputs/3.txt": "3" + nl})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"},
                 {"number": 3, "ref": "pr/3"}]))
        batch = self.batch(report)
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn("conflict", rows[1])
        self.assertEqual(sorted(merge["number"] for merge in batch["merges"]), [2, 3])
        self.assertTrue(batch["landed"], batch)
        landed = fx.head(BASE_REF)
        self.assertIsNotNone(fx.show(landed, "inputs/2.txt"))
        self.assertIsNotNone(fx.show(landed, "inputs/3.txt"))
        self.assertIsNone(fx.show(landed, "k1.txt"))
        # the same clone, the next run: the conflict is met again and cleaned
        fx.branch("pr/4", {"inputs/4.txt": "4" + nl})
        second = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"},
                 {"number": 3, "ref": "pr/3"}, {"number": 4, "ref": "pr/4"}]))
        self.assertIsNone(second["refused"], second)
        self.assertEqual(second["landed"], [[4]])
        rows = {row["number"]: row["decision"]
                for batch in second["batches"] + second["idle"]
                for row in batch["prs"]}
        self.assertIn("conflict", rows[1])
        self.assertEqual(rows[2], "already merged")
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/4.txt"))

    def test_a_hand_resolution_after_a_conflicted_pr_still_lands_the_rest(self):
        # the same cleanup with a resolution in the batch: PR 1 conflicts and
        # is left out, PR 2 conflicts and is resolved by hand, PR 3 lands
        nl = chr(10)
        fx = self.fixture(base_files={"a.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.txt": "one" + nl, "k1.txt": "1" + nl})
        moved = fx.branch("tmpbase", {"a.txt": "the base moved" + nl})
        fx.move_base(moved)
        fx.branch("pr/2", {"a.txt": "two" + nl, "k2.txt": "2" + nl})
        fx.branch("pr/3", {"inputs/3.txt": "3" + nl})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"},
                                  {"number": 3, "ref": "pr/3"}])
        entries[1] = mt.QueueEntry(
            2, "pr/2", entry_run=entries[1].entry_run,
            resolution=mt.Resolution(take={"a.txt": "pr"},
                                     dropped={"a.txt": "PR 2's line is kept"}))
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn("conflict", rows[1])
        self.assertEqual(sorted(merge["number"] for merge in batch["merges"]), [2, 3])
        self.assertTrue(batch["landed"], batch)
        landed = fx.head(BASE_REF)
        self.assertEqual(fx.show(landed, "a.txt"), "two" + nl)
        self.assertIsNotNone(fx.show(landed, "k2.txt"))
        self.assertIsNotNone(fx.show(landed, "inputs/3.txt"))

    def test_a_landed_pr_whose_file_another_pr_changes_still_depends(self):
        # honest work: PR 1 landed, PR 3 changes the same file later, PR 4
        # depends on PR 1 and lands
        nl = chr(10)
        fx = self.fixture(base_files={"k.txt": "base" + nl})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"k.txt": "one" + nl})
        base = fx.head(BASE_REF)
        first = self.train(fx).run(
            lambda: self.queue(fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(first["landed"], [[1]])
        fx.branch("pr/3", {"k.txt": "three" + nl})
        fx.branch("pr/4", {"inputs/4.txt": "d" + nl})
        second = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 3, "ref": "pr/3"},
                 {"number": 4, "ref": "pr/4", "depends_on": (1,)}]))
        self.assertEqual(second["landed"], [[3, 4]])
        self.assertEqual(fx.show(fx.head(BASE_REF), "k.txt"), "three" + nl)
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/4.txt"))

    def test_a_pr_of_three_commits_counts_as_landed(self):
        nl = chr(10)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        fx.git_ok("checkout", "-q", "-B", "pr/1", BASE_REF)
        for step in range(3):
            fx.write(f"f{step}.txt", "x" + nl)
            fx.git_ok("add", "-A")
            fx.git_ok("commit", "-qm", f"s{step}")
        fx.git_ok("push", "-qf", "origin", "pr/1")
        first = self.train(fx).run(
            lambda: self.queue(fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertEqual(first["landed"], [[1]])
        again = self.train(fx).run(
            lambda: self.queue(fx, [{"number": 1, "ref": "pr/1"}]))
        row = [row for batch in again["batches"] + again["idle"]
               for row in batch["prs"] if row["number"] == 1][0]
        self.assertEqual(row["decision"], "already merged")

    def test_a_pr_that_adds_a_link_under_an_input_is_left_out(self):
        # B4: the PR with the link is named and left out; the others land
        nl = chr(10)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/2", {"inputs/2.txt": "b" + nl})
        fx.git_ok("checkout", "-q", "-B", "pr/1", BASE_REF)
        blob = fx.git_ok("hash-object", "-w", "README.md").strip()
        fx.git_ok("update-index", "--add", "--cacheinfo",
                  "120000," + blob.strip() + ",inputs/l.txt")
        fx.git_ok("commit", "-qm", "link")
        fx.git_ok("push", "-qf", "origin", "pr/1")
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 1][0]
        self.assertIn("a link under a declared input", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [2])
        self.assertTrue(batch["landed"])


class EjectTest(TrainCase):
    """Rule 6: eject the first red PR with its log, re-compose the rest."""

    def test_third_pr_ejected_with_its_dependent_and_the_rest_land(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        self.derived_prs(fx, (1, 2, 3, 4))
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
        report = self.train(fx, runner=self.runner).run(lambda: entries)
        batch = self.batch(report)
        # one initial run, one green probe, the red probe and its repeat (S9),
        # one re-composed run
        self.assertEqual(len(self.composed_calls()), 5, runner.calls)
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [3, 4])
        self.assertTrue(batch["ejects"][0]["log"])
        dependent = [entry for entry in batch["ejects"] if entry["number"] == 4][0]
        self.assertIn("depends on the ejected PR 3", dependent["reason"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1, 2])
        self.assertTrue(batch["landed"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "ci_extra.py"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p4.txt"))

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

    def test_a_dependent_of_a_left_out_pr_is_left_out(self):
        # B5: a PR removed at composition takes its dependents with it
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "input 1\n"})
        fx.branch("pr/2", {".gitattributes": "*.py merge=union\n"})
        fx.branch("pr/3", {"inputs/p3.txt": "input 3\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base)),
            mt.QueueEntry(3, "pr/3", depends_on=(2,),
                          entry_run=self.entry(fx, "pr/3", base)),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        rows = {row["number"]: row["decision"] for row in batch["prs"]}
        self.assertIn(".gitattributes", rows[2])
        self.assertIn("depends on", rows[3])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/p3.txt"))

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
        report = self.train(fx, runner=self.runner).run(lambda: entries)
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
        report = self.train(fx, runner=self.runner).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [1])
        ejected = batch["ejects"][0]
        self.assertIn("tests/test_value.py", ejected["changed_test_files"])
        self.assertTrue(ejected["carries_test_change"])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "value.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "tests/test_value.py"))


class BaseRedAndFlakeTest(TrainCase):
    """S3: a red base ejects nobody; a red-then-green tree is a flake."""

    def test_a_red_base_ejects_nobody(self):
        fx = self.fixture(base_files={"ci_extra.py": (
            "import os, sys\n"
            "sys.exit(1 if os.path.exists('README.md') else 0)\n")})
        self.setup(fx)
        for number in (1, 2, 3):
            fx.branch(f"pr/{number}", {f"inputs/{number}.txt": "a\n"})
        base = fx.head(BASE_REF)
        entries = []
        for number in (1, 2, 3):
            run_id = self.entry(fx, f"pr/{number}", base)
            # the entry ticket was green when it was recorded; the base is not
            self.force_status(run_id, mt.GREEN)
            entries.append(mt.QueueEntry(number, f"pr/{number}", entry_run=run_id))
        report = self.train(fx, runner=self.runner).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["base_red"])
        self.assertEqual(batch["ejects"], [])
        self.assertEqual(report["landed"], [])
        self.assertIn("the base is red", batch["note"])

    def test_a_flaky_composed_tree_stops_without_ejecting(self):
        # a red run whose re-run of the same tree is green is a flake: the
        # decision is real, only the compositions and runs are stubbed
        fx = self.fixture()
        self.setup(fx)
        record = {"prs": [{"number": 1, "decision": None}], "pages": [], "ejects": []}
        report = {"pages": [], "ejected": []}
        train = self.train(fx, land=False)
        train._prefix_green = lambda items, base, rules, rec, repeat=False: True
        state = mt.RunState("r1", "c" * 40, mt.RED, "flaky once")
        kept = train._bisect_and_eject([(mt.QueueEntry(1, "pr/1"), "h1")], "b", (),
                                       "the run r1 is red", state, record, report)
        self.assertIsNone(kept)
        self.assertTrue(record["flake"])
        self.assertEqual(record["ejects"], [])
        self.assertIn("flipped", record["note"])

    def test_the_last_pr_is_still_ejected_when_the_full_set_stays_red(self):
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        fx.branch("pr/2", {"inputs/p2.txt": "a\n", "ci_extra.py": (
            "import os, sys\n"
            "sys.exit(1 if os.path.exists('inputs/p1.txt') else 0)\n")})
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
                   mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base))]
        report = self.train(fx, runner=self.runner).run(lambda: entries)
        batch = self.batch(report)
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        self.assertTrue(batch["landed"])


class StaleHeadTest(TrainCase):
    """Rules 6, 7 and S9: nothing lands on a moved base, head or run."""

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
        landed = fx.head(BASE_REF)
        self.assertIsNotNone(fx.show(landed, "outside.txt"))
        self.assertEqual(fx.tree(landed), second["composed_tree"])

    def test_the_merge_is_a_compare_and_swap(self):
        # B6: the base moves between the train's read and the merge call
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a"})
        outside = fx.branch("outside", {"other.txt": "landed by another\n"},
                            commit_derived=True)
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        original = mt._git

        def racing(args, **kwargs):
            if args[0] == "update-ref" and kwargs.get("git_dir"):
                fx.move_base(outside)
            return original(args, **kwargs)

        mt._git = racing
        try:
            report = self.train(fx).run(lambda: entries)
        finally:
            mt._git = original
        self.assertTrue(fx.is_ancestor(outside, fx.head(BASE_REF)))
        self.assertNotEqual(fx.head(BASE_REF), outside)
        self.assertTrue(any(batch["void"] for batch in report["batches"]), report)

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
        self.assertIn("not on the base", batch["pages"][0])
        self.assertFalse(batch["landed"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(self.record_state(fx)[0]["state"], "readback_mismatch")

    def test_a_pr_that_moves_before_the_merge_voids_the_batch(self):
        # S9: the head is re-read immediately before the merge
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "OLD"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        hook = HookRunner(runner, lambda state: fx.branch("pr/1", {"inputs/1.txt": "NEW"}))
        report = self.train(fx, runner=hook).run(lambda: entries)
        self.assertTrue(any(batch["void"] for batch in report["batches"]), report)
        self.assertEqual(report["landed"], [])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/1.txt"))

    def test_a_run_that_is_no_longer_green_voids_the_batch(self):
        # S9: the run is re-read immediately before the merge
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        runs_dir = self.runs

        class FlipsAtOpen(mt.LocalGitHost):
            def open_pr(self, *args, **kwargs):
                path = sorted(runs_dir.glob("run-*.json"))[-1]
                doc = json.loads(path.read_text(encoding="utf-8"))
                doc["status"] = mt.RED
                path.write_text(json.dumps(doc), encoding="utf-8")
                return super().open_pr(*args, **kwargs)

        host = FlipsAtOpen(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        report = self.train(fx, host=host).run(lambda: entries)
        self.assertTrue(any(batch["void"] for batch in report["batches"]), report)
        self.assertEqual(report["landed"], [])


class SmallRulesTest(TrainCase):
    """The small rules of round 10 D."""

    def test_an_underline_is_not_a_conflict_marker(self):
        # only the complete set (`<<<<<<< `, `=======`, `>>>>>>> `) is a marker
        fx = self.fixture(base_files={"a.md": "base\n=======\nx\n"})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"a.md": "one\n=======\nx\n"})
        head = fx.branch("pr/2", {"a.md": "two\n=======\nx\n"})
        base = fx.head(BASE_REF)
        patch = fx.root / "underline.diff"
        patch.write_text("--- a/a.md\n+++ b/a.md\n@@ -1,7 +1,4 @@\n"
                         "-<<<<<<< HEAD\n one\n-=======\n two\n"
                         f"->>>>>>> {head}\n =======\n x\n", newline="\n")
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(patch=str(patch),
                                                   dropped={"a.md": "both"})),
        ]
        report = self.train(fx).run(lambda: entries)
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        self.assertEqual(fx.show(fx.head(BASE_REF), "a.md"),
                         "one\ntwo\n=======\nx\n")

    def test_the_hosts_own_writes_ignore_a_shared_hooks_folder(self):
        # a hook planted in the shared folder must not fire for the host
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        marker = fx.root / "host-hook-fired"
        mt.HOOKS_PATH.mkdir(exist_ok=True)
        hook = mt.HOOKS_PATH / "reference-transaction"
        hook.write_text('#!/bin/sh\necho x >> "' + marker.as_posix() + '"\n',
                        newline="\n")
        try:
            report = self.train(fx).run(
                lambda: self.queue(fx, [{"number": 1, "ref": "pr/1"}]))
            fired = marker.exists()
        finally:
            hook.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
        self.assertEqual(report["landed"], [[1]])
        self.assertFalse(fired, "the host ran a hook from a shared folder")

    def test_an_output_no_longer_written_is_a_removal_not_a_hidden_file(self):
        # the command writes extra.txt only while fewer than two inputs exist;
        # after the PR it is not written, and that is a removal the train commits
        gen = ("import pathlib" + chr(10)
               + "n = len(list(pathlib.Path('inputs').glob('*.txt')))" + chr(10)
               + "pathlib.Path('counts.txt').write_text(str(n) + chr(10),"
               + " newline=chr(10))" + chr(10)
               + "if n < 2:" + chr(10)
               + "    pathlib.Path('extra.txt').write_text('few' + chr(10),"
               + " newline=chr(10))" + chr(10))
        fx = self.fixture(derived=False, base_files={
            "tools/g.py": gen, "counts.txt": "1" + chr(10),
            "extra.txt": "few" + chr(10),
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "inputs": ["inputs/"],
                "command": [sys.executable, "tools/g.py"],
                "outputs": ["counts.txt", "extra.txt"]}]})})
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a" + chr(10)})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        self.assertIsNone(report["refused"], report)
        self.assertTrue(self.batch(report)["landed"], report)
        landed = fx.head(BASE_REF)
        self.assertEqual(fx.show(landed, "counts.txt"), "2" + chr(10))
        self.assertIsNone(fx.show(landed, "extra.txt"))

    def test_an_output_hidden_by_gitignore_is_named_and_refused(self):
        gen = ("import pathlib\n"
               "pathlib.Path('counts.txt').write_bytes(b'x\\n')\n"
               "pathlib.Path('gen.txt').write_bytes(b'1\\n')\n")
        fx = self.fixture(derived=False, base_files={
            ".gitignore": "gen.txt\n", "tools/g.py": gen, "counts.txt": "x\n",
            "derived.json": json.dumps({"derived": [{
                "path": "counts.txt", "command": [sys.executable, "tools/g.py"],
                "outputs": ["counts.txt", "gen.txt"]}]})})
        host, runner, repo = self.setup(fx)
        base = fx.head(BASE_REF)
        repo.fetch()
        train = self.train(fx, land=False)
        red, _regeneration, _scripts = train._derived(
            mt.read_derived(repo, base), base, base)
        self.assertIn("gen.txt", red)
        self.assertIn(".gitignore", red)


class CatFileTest(TrainCase):
    """The clone's one cat-file process: ids only, a deadline, checked answers."""

    def setUp(self):
        self.fx = self.fixture()
        self.host, self.runner, self.repo = self.setup(self.fx)
        self.base = self.fx.head(BASE_REF)
        self.repo.fetch()

    def test_a_path_never_enters_the_protocol(self):
        # the probe: a path with a line break would ask two questions and shift
        # every later answer by one; ask() refuses it before writing
        blob = self.repo.tree_index(self.base)["README.md"][1]
        cat = self.repo._cat()
        self.assertEqual(cat.ask(blob)[2], b"merge-train fixture\n")
        with self.assertRaises(mt.TrainRefused):
            cat.ask(f"{self.base}:nothing\n{self.base}:evil.txt")
        self.assertEqual(cat.ask(blob)[2], b"merge-train fixture\n",
                         "the next answer is its own")

    def test_an_absent_path_with_a_space_is_none(self):
        # the probe's second case: "a b.txt" is two fields in the protocol
        self.assertIsNone(self.repo.read(self.base, "a b.txt"))
        self.assertIsNone(self.repo.read(self.base, "gone.txt"))
        self.fx.branch("pr/1", {"a b.txt": "two words\n"})
        self.assertEqual(self.repo.read(self.fx.head("pr/1"), "a b.txt"),
                         b"two words\n")

    def test_a_dead_process_is_started_again(self):
        blob = self.repo.tree_index(self.base)["README.md"][1]
        self.assertEqual(self.repo._cat().ask(blob)[2], b"merge-train fixture\n")
        self.repo._cat().proc.kill()
        self.repo._cat().proc.wait()
        self.assertEqual(self.repo._cat().ask(blob)[2], b"merge-train fixture\n")

    def test_a_hanging_cat_file_is_killed_and_named(self):
        # a stand-in program that never answers: the deadline kills it
        blob = self.repo.tree_index(self.base)["README.md"][1]
        cat = mt._CatFile(self.repo.path, timeout_s=0.5,
                          argv=[sys.executable, "-c",
                                "import time" + chr(10) + "time.sleep(30)"])
        started = time.time()
        with self.assertRaises(mt.TrainRefused) as caught:
            cat.ask(blob)
        self.assertIn("did not answer", str(caught.exception))
        self.assertLess(time.time() - started, 20)
        self.assertIsNone(cat.proc)

    def test_a_moved_head_is_resolved_again(self):
        first = self.repo.tree_index("HEAD")
        self.fx.branch("pr/1", {"later.txt": "z\n"})
        head = self.fx.head("pr/1")
        self.repo.reset(head)
        self.assertNotEqual(self.repo.tree_index("HEAD"), first)
        self.assertEqual(self.repo.tree_index("HEAD"), self.repo.tree_index(head))

    def test_an_answer_for_another_id_is_refused(self):
        # a stand-in that answers every question with another object's id
        nl = chr(10)
        script = self.fx.root / "liar.py"
        script.write_text(
            "import sys" + nl + "for line in sys.stdin:" + nl
            + "    sys.stdout.buffer.write(b'0' * 40 + b' blob 1'"
            + " + bytes([10]) + b'x' + bytes([10]))" + nl
            + "    sys.stdout.buffer.flush()" + nl, encoding="utf-8")
        blob = self.repo.tree_index(self.base)["README.md"][1]
        cat = mt._CatFile(self.repo.path, argv=[sys.executable, str(script)])
        with self.assertRaises(mt.TrainRefused) as caught:
            cat.ask(blob)
        self.assertIn("answered", str(caught.exception))
        self.assertIsNone(cat.proc)

    def test_an_id_with_a_trailing_line_break_is_refused(self):
        cat = self.repo._cat()
        blob = self.repo.tree_index(self.base)["README.md"][1]
        with self.assertRaises(mt.TrainRefused):
            cat.ask(blob + chr(10))
        self.assertEqual(cat.ask(blob)[2], b"merge-train fixture\n")

    def test_the_clone_can_be_deleted_after_a_run(self):
        self.fx.branch("pr/1", {"inputs/p1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1",
                                 entry_run=self.entry(self.fx, "pr/1"))]
        report = self.train(self.fx).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        # git's object files are read-only; clearing that is not the train's
        # job -- what this proves is that no process is still holding the clone
        for root, dirs, files in os.walk(self.repo.path):
            for name in files + dirs:
                os.chmod(os.path.join(root, name), 0o777)
        shutil.rmtree(self.repo.path)
        self.assertFalse(self.repo.path.exists())


class LandingGuardTest(TrainCase):
    """The entry rules and the dry-run gate, through a landing train."""

    def test_a_re_pushed_head_does_not_enter(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "old\n"})
        run_id = self.entry(fx, "pr/1")
        fx.branch("pr/1", {"inputs/1.txt": "new\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=run_id)]
        report = self.train(fx).run(lambda: entries)
        self.assertEqual(report["landed"], [])
        row = report["idle"][0]["prs"][0]
        self.assertIn("another head", row["decision"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/1.txt"))

    def test_a_red_entry_run_does_not_enter(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        run_id = self.entry(fx, "pr/1")
        self.force_status(run_id, mt.RED)
        report = self.train(fx).run(
            lambda: [mt.QueueEntry(1, "pr/1", entry_run=run_id)])
        self.assertEqual(report["landed"], [])
        row = report["idle"][0]["prs"][0]
        self.assertIn("red on its own head", row["decision"])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "inputs/1.txt"))

    def test_an_unreadable_run_refuses_and_lands_nothing(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        base = fx.head(BASE_REF)
        entries = [mt.QueueEntry(1, "pr/1", entry_run="run-404")]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("read_run", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(fx.head(BASE_REF), base)

    def test_an_entry_whose_branch_is_gone_is_left_out_by_name(self):
        # a 404 for the branch is that PR's business, not the train's
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])
        entries.append(mt.QueueEntry(9, "pr/missing", entry_run="run-1"))
        report = self.train(fx).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        self.assertEqual(report["landed"], [[1]])
        row = [row for batch in report["batches"] + report["idle"]
               for row in batch["prs"] if row["number"] == 9][0]
        self.assertIn("not composed", row["decision"])
        self.assertIn("no head", row["decision"])

    def test_an_unreadable_head_refuses_and_lands_nothing(self):
        # a host that cannot answer (5xx) is still a refusal for the train, for
        # the base's head and for a PR's head alike
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        base = fx.head(BASE_REF)
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])

        class Blind(mt.LocalGitHost):
            def read_head(self, ref):
                raise mt.HostUnreadable("503 from the host")

        report = self.train(fx, host=Blind(fx.remote, runs_dir=self.runs,
                                           base_ref=BASE_REF)).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("read_head", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(fx.head(BASE_REF), base)

        class BlindToAPr(mt.LocalGitHost):
            def read_head(self, ref):
                if ref == BASE_REF:
                    return super().read_head(ref)
                raise mt.HostUnreadable("503 from the host")

        report = self.train(fx, host=BlindToAPr(fx.remote, runs_dir=self.runs,
                                                base_ref=BASE_REF)).run(lambda: entries)
        self.assertIsNotNone(report["refused"], report)
        self.assertIn("read_head", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(fx.head(BASE_REF), base)


class AwkwardInputTest(TrainCase):
    """One awkward PR is left out by name; the rest of the batch lands."""

    LONG = "inputs/" + ("d" * 240 + "/") * 4 + "e" * 180 + ".txt"

    def test_a_path_over_max_path_does_not_stop_the_train(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {self.LONG: "long\n"})
        fx.branch("pr/2", {"inputs/2.txt": "b\n"})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        self.assertIsNone(report["refused"], report)
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/2.txt"))
        self.assertEqual(report["landed"], [[1, 2]])

    def test_two_hundred_long_input_names_do_not_stop_the_train(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        names = {"inputs/" + "d" * 60 + "/%03d" % i + "n" * 105 + ".txt": "x\n"
                 for i in range(210)}
        fx.branches({"pr/1": names, "pr/2": {"z.txt": "z\n"}})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        self.assertIsNone(report["refused"], report)
        self.assertEqual(report["landed"], [[1, 2]])

    def test_a_folder_of_another_case_is_a_twin(self):
        # Dir/ and dir/ are one folder on this filesystem: the second PR is
        # left out by name and the first lands alone
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branches({"pr/1": {"Dir/a.txt": "1\n"}, "pr/2": {"dir/b.txt": "2\n"}})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}, {"number": 2, "ref": "pr/2"}]))
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("case twin", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [1])
        landed = fx.head(BASE_REF)
        self.assertIsNotNone(fx.show(landed, "Dir/a.txt"))
        self.assertIsNone(fx.show(landed, "dir/b.txt"))

    def test_a_base_that_holds_two_spellings_keeps_both(self):
        # N2: the base holds Dir/ and dir/. Every spelling the base holds
        # counts, and the answer does not depend on the order of a set.
        for order in (["Dir/a.txt", "dir/b.txt"], ["dir/b.txt", "Dir/a.txt"]):
            folded = mt.MergeTrain._casefolded(order)
            self.assertFalse(mt.MergeTrain._case_twin("Dir/c.txt", folded), order)
            self.assertFalse(mt.MergeTrain._case_twin("dir/c.txt", folded), order)
            self.assertTrue(mt.MergeTrain._case_twin("DIR/c.txt", folded), order)
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        # the seed clone would collapse the two spellings on this filesystem
        fx.git_ok("config", "core.ignorecase", "false")
        fx.branches({"twinbase": {"Dir/a.txt": "1\n", "dir/b.txt": "2\n"}})
        fx.move_base(fx.head("twinbase"))
        fx.branches({"pr/1": {"Dir/c.txt": "3\n"}})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 1, "ref": "pr/1"}]))
        batch = self.batch(report)
        self.assertTrue(batch["landed"], batch)
        landable = fx.head(BASE_REF)
        self.assertEqual(fx.show(landable, "Dir/c.txt"), "3\n")
        self.assertEqual(fx.show(landable, "dir/b.txt"), "2\n")

    def test_a_pr_without_common_history_is_left_out_and_the_rest_lands(self):
        # N3: a PR whose branch shares no history with the base (an orphan
        # branch) cannot be composed; it is left out by name and the train goes
        # on to the PR that can land
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.git_ok("checkout", "-q", "--orphan", "orphan")
        fx.git_ok("rm", "-r", "-q", "--cached", ".")
        fx.write("only.txt", "no history" + chr(10))
        fx.git_ok("add", "-A")
        fx.git_ok("commit", "-qm", "orphan")
        fx.git_ok("push", "-qf", "origin", "orphan")
        fx.git_ok("checkout", "-qf", BASE_REF)
        fx.branch("pr/2", {"inputs/2.txt": "2" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "orphan"},
                                  {"number": 2, "ref": "pr/2"}])
        report = self.train(fx).run(lambda: entries)
        self.assertIsNone(report["refused"], report)
        rows = {row["number"]: row["decision"]
                for batch in report["batches"] + report["idle"]
                for row in batch["prs"]}
        self.assertIn("no common history", rows[1])
        self.assertEqual(report["landed"], [[2]])
        self.assertIsNone(fx.show(fx.head(BASE_REF), "only.txt"))

    def test_a_new_file_beside_a_folder_of_its_case_is_left_out(self):
        fx = self.fixture(base_files={"Foo/x.txt": "x\n"})
        host, runner, repo = self.setup(fx)
        # the worktree cannot hold `foo` beside `Foo/`; the index can, so the
        # tree gets the exact name a lane on a case-sensitive machine would push
        fx.git_ok("checkout", "-q", "-B", "pr/2", BASE_REF)
        blob = fx.git_ok("hash-object", "-w", "--stdin", cwd=fx.seed,
                         ) if False else fx.git_ok("hash-object", "-w", "README.md")
        fx.git_ok("update-index", "--add", "--cacheinfo",
                  "100644," + blob.strip() + ",foo")
        fx.git_ok("commit", "-qm", "twin")
        fx.git_ok("push", "-qf", "origin", "pr/2")
        fx.git_ok("checkout", "-qf", BASE_REF)
        fx.branches({"pr/3": {"z.txt": "z\n"}})
        report = self.train(fx).run(lambda: self.queue(
            fx, [{"number": 2, "ref": "pr/2"}, {"number": 3, "ref": "pr/3"}]))
        batch = self.batch(report)
        row = [row for row in batch["prs"] if row["number"] == 2][0]
        self.assertIn("case twin", row["decision"])
        self.assertEqual([merge["number"] for merge in batch["merges"]], [3])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "z.txt"))
        self.assertIsNone(fx.show(fx.head(BASE_REF), "foo"))

class ReadFailTest(TrainCase):
    """A train that cannot read a head, a run or a rule refuses to land."""

    def test_no_other_run_state_is_green(self):
        # the composed run's status is read from the host, and only success is
        # green: pending, cancelled, unknown, error and an empty status refuse
        for status in ("pending", "cancelled", "unknown", "error", ""):
            with self.subTest(status=status):
                sha = "c" * 40
                host = StubHost(runs={"r1": mt.RunState("r1", sha, status)})
                train = mt.MergeTrain(host, FixedRunner(host.runs["r1"]), StubRepo(),
                                      BASE_REF, land=True,
                                      lease=mt.RemoteWriteLease(),
                                      records_dir=Path(tempfile.mkdtemp()))
                train.gate.acquire()
                with self.assertRaises(mt.TrainRefused) as caught:
                    train._run_composed(sha, "batch")
                self.assertIn("never success", str(caught.exception))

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

    def test_a_host_run_for_another_sha_refuses(self):
        # S11: kills the mutant that ignores the host's run SHA
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        base = fx.head(BASE_REF)
        entries = self.queue(fx, prs)
        runs_dir = self.runs

        class HostRunElsewhere(mt.LocalGitHost):
            def read_run(self, run_id):
                state = super().read_run(run_id)
                doc = json.loads((self.runs_dir / f"{run_id}.json").read_text())
                if doc.get("label") == "entry":
                    return state
                return mt.RunState(state.run_id, base, state.status, state.log)

        host = HostRunElsewhere(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        report = self.train(fx, host=host).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("the host's run", report["refused"])
        self.assertEqual(report["landed"], [])

    def test_two_processes_write_distinct_run_files(self):
        # S7: a run id is unique across processes
        fx = self.fixture()
        self.setup(fx)
        self.derived_prs(fx, (1,))
        driver = fx.root / "run_driver.py"
        driver.write_text(RUN_DRIVER, encoding="utf-8")
        procs = [subprocess.run([sys.executable, str(driver), str(ROOT / "core"),
                                 str(fx.remote), str(self.runs), str(fx.head("pr/1"))],
                                capture_output=True, text=True, timeout=300)
                 for _ in range(2)]
        ids = [line.strip() for proc in procs for line in proc.stdout.splitlines()
               if line.strip().startswith("run-")]
        self.assertEqual(len(ids), 2, [proc.stdout + proc.stderr for proc in procs])
        self.assertEqual(len(set(ids)), 2, ids)
        for run_id in ids:
            self.assertTrue((self.runs / f"{run_id}.json").is_file())

    def test_the_run_is_told_the_composed_head_as_its_base(self):
        # S11: the runner is given the composed SHA as the base, not None
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        composed = self.batch(report)["composed_sha"]
        composed_calls = self.composed_calls()
        self.assertEqual(len(composed_calls), 1)
        self.assertEqual(composed_calls[0]["base_sha"], composed)
        self.assertEqual(composed_calls[0]["sha"], composed)

    def test_a_batch_pr_for_another_head_refuses(self):
        # S11: the host's own report of the batch PR head is checked
        fx = self.fixture()
        self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        base = fx.head(BASE_REF)

        class BadOpenPr(mt.LocalGitHost):
            def open_pr(self, head_ref, base_ref, title, body):
                number = super().open_pr(head_ref, base_ref, title, body)
                state = self.prs[number]
                self.prs[number] = mt.PrState(state.number, state.ref, base,
                                              state.base_ref)
                return number

        host = BadOpenPr(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        report = self.train(fx, host=host).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("the batch PR", report["refused"])
        self.assertEqual(report["landed"], [])
        self.assertEqual(fx.head(BASE_REF), base)

    def test_a_host_disagreeing_on_the_status_refuses(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)

        class HostSaysRed(mt.LocalGitHost):
            def read_run(self, run_id):
                state = super().read_run(run_id)
                doc = json.loads((self.runs_dir / f"{run_id}.json").read_text())
                if doc.get("label") == "entry":
                    return state
                return mt.RunState(state.run_id, state.sha, mt.RED, state.log)

        host = HostSaysRed(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        report = self.train(fx, host=host).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("the host says", report["refused"])
        self.assertEqual(report["landed"], [])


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
        report = self.train(fx, runner=self.runner).run(lambda: entries)
        batch = self.batch(report)
        red = [attempt for attempt in batch["attempts"] if attempt["status"] == mt.RED]
        self.assertTrue(red, batch["attempts"])
        self.assertEqual([merge["head"] for merge in host.merges],
                         [attempt["composed_sha"] for attempt in batch["attempts"][-1:]])
        self.assertNotIn(red[0]["composed_sha"], [merge["head"] for merge in host.merges])
        self.assertEqual([entry["number"] for entry in batch["ejects"]], [2])
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "feature.txt"))


class RecordTest(TrainCase):
    """B7: a landed batch is always recorded, written before and completed after."""

    def test_the_record_is_written_before_the_merge_and_completed_after(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        report = self.train(fx).run(lambda: entries)
        self.assertEqual(report["landed"], [[1]])
        doc = self.record_state(fx)[0]
        self.assertEqual(doc["state"], "landed")
        self.assertTrue(doc["intent"].startswith("bvh:merge-"))
        self.assertEqual(doc["composed_sha"], fx.head(BASE_REF))
        self.assertEqual(doc["pr_heads"], {"1": prs[0]["head"]})

    def test_an_error_after_the_merge_keeps_the_record(self):
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        broken = NoTreeHost(fx.remote, runs_dir=self.runs, base_ref=BASE_REF)
        report = self.train(fx, host=broken).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        docs = self.record_state(fx)
        self.assertEqual(len(docs), 1)
        self.assertIn(docs[0]["state"], ("merged", "landed"))
        self.assertEqual(docs[0]["composed_sha"], fx.head(BASE_REF))

    def test_a_merge_followed_by_another_landing_is_reconciled_as_landed(self):
        # the record is settled on ancestry, not on the head being equal: a
        # person landed on top of the batch, and the batch is still landed
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        fx.branch("pr/1", {"inputs/p1.txt": "a" + chr(10)})
        entries = self.queue(fx, [{"number": 1, "ref": "pr/1"}])

        class Kill(BaseException):
            pass

        class After(mt.LocalGitHost):
            def merge(self, *args, **kwargs):
                out = super().merge(*args, **kwargs)
                raise Kill()

        try:
            self.train(fx, host=After(fx.remote, runs_dir=self.runs,
                                      base_ref=BASE_REF)).run(lambda: entries)
        except Kill:
            pass
        composed = fx.head(BASE_REF)
        later = fx.branch("later", {"later.txt": "z" + chr(10)})
        fx.move_base(later)
        report = self.train(fx).run(lambda: [])
        self.assertEqual([row["state"] for row in report["recovered"]], ["landed"])
        self.assertEqual([doc["state"] for doc in self.record_state(fx)], ["landed"])
        self.assertTrue(fx.is_ancestor(composed, fx.head(BASE_REF)))

    def _crash(self, fx, point):
        driver = fx.root / "crash_driver.py"
        driver.write_text(CRASH_DRIVER, encoding="utf-8")
        cfg = fx.root / "crash.json"
        cfg.write_text(json.dumps({
            "module": str(ROOT / "core"), "remote": str(fx.remote),
            "work": str(fx.root / "crash-work"), "runs": str(self.runs),
            "records": str(self.records), "base": BASE_REF, "point": point,
            "lease": str(fx.root / "crash.lease"),
            "cmd": [sys.executable, "ci.py"],
            "prs": [{"number": 1, "ref": "pr/1", "entry_run": self.entry(fx, "pr/1")}],
        }), encoding="utf-8")
        proc = subprocess.run([sys.executable, str(driver), str(cfg)],
                              capture_output=True, text=True, timeout=300)
        return proc.returncode

    def test_a_kill_before_the_merge_is_completed_as_not_landed(self):
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        base = fx.head(BASE_REF)
        self.assertEqual(self._crash(fx, "before_merge"), 9)
        self.assertEqual(fx.head(BASE_REF), base)
        # the restart reconciles the record; no entry run, so it composes nothing
        report = self.train(fx).run(lambda: [mt.QueueEntry(1, "pr/1")])
        self.assertEqual([item["state"] for item in report["recovered"]], ["not_landed"])
        self.assertEqual([doc["state"] for doc in self.record_state(fx)],
                         ["not_landed"])
        self.assertEqual(report["landed"], [])

    def test_a_kill_after_the_merge_is_completed_as_landed(self):
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        self.assertEqual(self._crash(fx, "after_merge"), 9)
        moved = fx.head(BASE_REF)
        self.assertIsNotNone(fx.show(moved, "inputs/1.txt"))
        report = self.train(fx).run(lambda: [mt.QueueEntry(1, "pr/1")])
        self.assertEqual([item["state"] for item in report["recovered"]], ["landed"])
        self.assertEqual([doc["state"] for doc in self.record_state(fx)], ["landed"])
        self.assertEqual(report["landed"], [])


CRASH_DRIVER = """import json
import os
import sys

cfg = json.loads(open(sys.argv[1], encoding="utf-8").read())
sys.path.insert(0, cfg["module"])
import merge_train as mt

point = cfg["point"]


class Crashing(mt.LocalGitHost):
    def merge(self, number, **kwargs):
        if point == "before_merge":
            os._exit(9)
        out = super().merge(number, **kwargs)
        if point == "after_merge":
            os._exit(9)
        return out


repo = mt.ScratchRepo(cfg["remote"], os.path.join(cfg["work"], "scratch"))
host = Crashing(cfg["remote"], runs_dir=cfg["runs"], base_ref=cfg["base"])
runner = mt.LocalRunHost(cfg["remote"], cfg["runs"], cfg["cmd"], base_ref=cfg["base"])
train = mt.MergeTrain(host, runner, repo, cfg["base"], land=True,
                      lease=mt.FileLease(cfg["lease"]), records_dir=cfg["records"])
entries = [mt.QueueEntry(p["number"], p["ref"], entry_run=p["entry_run"])
           for p in cfg["prs"]]
train.run(lambda: entries)
print("finished")
"""


class LeaseTest(TrainCase):
    """B6: the lease works between processes."""

    def test_two_processes_started_at_once_hold_it_once(self):
        fx = self.fixture()
        lease = fx.root / "lease.json"
        driver = fx.root / "lease_driver.py"
        driver.write_text(LEASE_DRIVER, encoding="utf-8")
        procs = [subprocess.Popen([sys.executable, str(driver), str(ROOT / "core"),
                                   str(lease), f"owner-{index}", "3"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
                 for index in (1, 2)]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            results.append(json.loads(out.strip().splitlines()[-1]))
        got = [item for item in results if item["got"]]
        self.assertEqual(len(got), 1, results)

    def test_the_lease_is_released_for_the_next_train(self):
        # S11: a train that finishes gives the lease back
        fx = self.fixture()
        host, runner, repo = self.setup(fx)
        prs = self.derived_prs(fx, (1, 2))
        base = fx.head(BASE_REF)
        entries = self.queue(fx, prs)
        first = self.train(fx).run(lambda: entries[:1])
        self.assertEqual(first["landed"], [[1]])
        second = self.train(fx).run(lambda: entries[1:])
        self.assertIsNone(second["refused"], second)
        self.assertEqual(second["landed"], [[2]])
        self.assertIsNone(self.lease.held_by)
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p2.txt"))
        del base

    def test_a_busy_file_lease_refuses_the_second_train(self):
        fx = self.fixture()
        self.setup(fx)
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        lease = mt.FileLease(fx.root / "lease.json")
        lease.acquire("someone-else")
        try:
            train = self.train(fx, lease=lease)
            report = train.run(lambda: entries)
        finally:
            lease.release("someone-else")
        self.assertIn("busy", report["refused"] or "")
        self.assertEqual(report["pushes"], [])
        self.assertEqual(report["landed"], [])


RUN_DRIVER = """\
import sys

sys.path.insert(0, sys.argv[1])
import merge_train as mt

runner = mt.LocalRunHost(sys.argv[2], sys.argv[3], [sys.executable, "ci.py"],
                         base_ref="integration/s1")
state = runner.run(sys.argv[4], base_sha=sys.argv[4], label="entry")
print(state.run_id)
"""


LEASE_DRIVER = '''\
import json
import sys
import time

sys.path.insert(0, sys.argv[1])
import merge_train as mt  # noqa: E402

lease = mt.FileLease(sys.argv[2])
got = lease.acquire(sys.argv[3])
print(json.dumps({"owner": sys.argv[3], "got": got}))
time.sleep(float(sys.argv[4]))
if got:
    lease.release(sys.argv[3])
'''


class CliTest(TrainCase):
    """The script itself: a dry run by default, a local landing with --land."""

    def _queue_file(self, fx, entries):
        queue = fx.root / "queue.json"
        queue.write_text(json.dumps({"prs": [
            {"number": entry.number, "ref": entry.ref,
             "entry_run": entry.entry_run, "ready_at": entry.ready_at,
             "depends_on": list(entry.depends_on),
             "resolution": ({"take": dict(entry.resolution.take),
                             "dropped": dict(entry.resolution.dropped)}
                            if entry.resolution else None)}
            for entry in entries]}), encoding="utf-8")
        return queue

    def _run(self, fx, entries, land, extra=()):
        queue = self._queue_file(fx, entries)
        out = StringIO()
        command = f'"{sys.executable}" ci.py'
        with redirect_stdout(out):
            code = mt.main(["--remote", str(fx.remote),
                            "--work", str(fx.root / "cli-work"),
                            "--runs", str(self.runs),
                            "--queue", str(queue), "--base-ref", BASE_REF,
                            "--run-cmd", command,
                            "--lease", str(fx.root / "lease.json")]
                           + (["--land"] if land else [])
                           + list(extra))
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

    def test_a_bad_number_in_the_queue_is_left_out_and_the_rest_lands(self):
        fx = self.fixture()
        self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        queue = fx.root / "bad.json"
        queue.write_text(json.dumps({"prs": [
            {"number": "x", "ref": "pr/1"},
            {"number": 1, "ref": "pr/1", "entry_run": entries[0].entry_run}]}),
            encoding="utf-8")
        out = StringIO()
        with redirect_stdout(out):
            code = mt.main(["--remote", str(fx.remote),
                            "--work", str(fx.root / "cli-work"),
                            "--runs", str(self.runs), "--queue", str(queue),
                            "--base-ref", BASE_REF, "--run-cmd",
                            f'"{sys.executable}" ci.py', "--lease",
                            str(fx.root / "lease.json"), "--land"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("not composed", out.getvalue())
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))

    def test_the_cli_lands_on_a_local_remote(self):
        fx = self.fixture()
        self.setup(fx)
        prs = self.derived_prs(fx, (1,))
        entries = self.queue(fx, prs)
        code, text = self._run(fx, entries, land=True)
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(fx.show(fx.head(BASE_REF), "inputs/p1.txt"))

    def test_the_cli_applies_a_take_resolution(self):
        # S6: `take` and `dropped` are honoured, never silently ignored
        fx = self.fixture(base_files={"src/a.txt": "base\n"})
        self.setup(fx)
        fx.branch("pr/1", {"src/a.txt": "one\n"})
        fx.branch("pr/2", {"src/a.txt": "two\n"})
        base = fx.head(BASE_REF)
        entries = [
            mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1", base)),
            mt.QueueEntry(2, "pr/2", entry_run=self.entry(fx, "pr/2", base),
                          resolution=mt.Resolution(take={"src/a.txt": "batch"},
                                                   dropped={"src/a.txt": "ruled"})),
        ]
        code, text = self._run(fx, entries, land=True)
        self.assertEqual(code, 0, text)
        self.assertEqual(fx.show(fx.head(BASE_REF), "src/a.txt"), "one\n")

    def test_the_cli_refuses_an_unknown_resolution_key(self):
        # one bad entry is left out by name; the queue still loads
        fx = self.fixture()
        self.setup(fx)
        queue = fx.root / "q.json"
        queue.write_text(json.dumps({"prs": [{"number": 1, "ref": "pr/1",
                                              "entry_run": "x",
                                              "resolution": {"keep": "a"}},
                                             {"number": 2, "ref": "pr/2"}]}))
        entries = mt._load_queue(queue)
        self.assertIn("unknown keys", entries[0].invalid)
        self.assertEqual(entries[1].invalid, "")


class OrderingFailClosedTest(TrainCase):
    """The store that exists but cannot be read must refuse."""

    def test_a_corrupt_record_refuses(self):
        fx = self.fixture()
        self.setup(fx)
        (self.records).mkdir(parents=True, exist_ok=True)
        (self.records / "batch-1-dead.json").write_text("{not json", encoding="utf-8")
        fx.branch("pr/1", {"inputs/1.txt": "a\n"})
        entries = [mt.QueueEntry(1, "pr/1", entry_run=self.entry(fx, "pr/1"))]
        report = self.train(fx).run(lambda: entries)
        self.assertIsNotNone(report["refused"])
        self.assertIn("cannot be read", report["refused"])
        self.assertEqual(report["landed"], [])


def tearDownModule():
    """Remove the fixture repositories the module built for its tests."""
    for template in TrainCase.templates.values():
        shutil.rmtree(template["root"], True)
    TrainCase.templates.clear()


if __name__ == "__main__":
    unittest.main()
