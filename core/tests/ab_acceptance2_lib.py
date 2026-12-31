#!/usr/bin/env python3
"""Fixtures of the second A/B acceptance file: repository, evidence, command line.

A `Repo` is one git repository for all scenes, written with `git fast-import`; a
`Line` is one integration branch in it; a `Scene` is one sprint's evidence and
owns every piece of its data (nothing mutable is shared). The tool is only ever
given an argument list and files. To save the start of 250 interpreters, two
child processes run `core/sprint_ab.py` as `__main__` again and again with a new
`sys.argv`; `fresh=True` starts a real process. Nothing here imports the tool.
"""
import copy
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
HERE = Path(__file__).resolve().parent
CORE = Path(os.environ.get("AB_CORE") or HERE.parent).resolve()
TOOL = CORE / "sprint_ab.py"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))
import ab_files  # noqa: E402 - the shared state's own acts (AB-1#9)
WORKERS = 2
LIMIT_S = 60
ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
ENV["PYTHONIOENCODING"] = "utf-8"
GIT_ENV = dict(ENV, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
VERIFY, PINNED = "Verify", "Pinned check"
STEPS = {VERIFY: "Run everything", PINNED: "Pinned suites"}
MANIFEST, BASELINE = "docs/ab/manifest.json", "docs/baseline/baseline.json"
DECLARED = "docs/ab/declarations/%s.json"
PLOT, LOG = "plots/tide.json", "log.txt"
QUAY = "lib/harbor/tests/test_quay.py"
BUOY = "lib/harbor/tests/test_buoy.py"
CHART = "lib/harbor/tests/data/depths.csv"
ROPE = "tools/tests/test_rope.py"
SOURCE = "lib/harbor/tide.py"

def source(owner, *names, note="", base="unittest.TestCase"):
    """A test file; `test_x!skip` marks a test whose result is not a pass."""
    rows = ["    def %s(self): pass%s" % (name.split("!")[0], "  #!" + name.split("!")[1]
                                          if "!" in name else "") for name in names]
    return ("import unittest\n# %s\nclass %s(%s):\n%s\n"
            % (note, owner, base, "\n".join(rows))).encode()

def base_files():
    return {QUAY: source("Quay", "test_moor", "test_cast", "test_fog!skipped"),
            BUOY: source("Buoy", "test_ring", "test_light"),
            CHART: b"spot,depth\nnorth,4\n", ROPE: source("Rope", "test_knot"),
            SOURCE: b"LEVEL = 3\n", "tools/rope.py": b"LENGTH = 9\n"}

def manifest(**changes):
    data = {"schema": "bvh.ab.manifest/1", "suites": ["lib/harbor/tests", "tools/tests"],
            "workflows": [VERIFY, PINNED], "test_steps": dict(STEPS), "commands": [],
            "outputs": [PLOT, LOG]}
    data.update(changes)
    return json.dumps(data).encode()



def results(tree):
    """{test id: result} as unittest would run the tree, inherited tests included."""
    out = {}
    for path, (_mode, data) in sorted(tree.items()):
        if not re.fullmatch(r"(.*/)?tests/(.*/)?test_\w+\.py", path):
            continue
        classes, owner = {}, ""
        for line in data.decode("utf-8").splitlines():
            found = re.match(r"class (\w+)\((.*)\):", line)
            if found:
                owner = found.group(1)
                bases = [one.strip() for one in found.group(2).split(",")]
                classes[owner] = {}
                for base in bases:
                    classes[owner].update(classes.get(base, {}))
                if "unittest.TestCase" in bases:
                    classes[owner][""] = ""
            found = re.match(r"    def (test_\w+)\(.*?(?:#!(\w+))?$", line)
            if found:
                classes[owner][found.group(1)] = found.group(2) or "pass"
        for owner, methods in classes.items():
            if "" in methods:
                out.update({"%s::%s.%s" % (path, owner, name): value
                            for name, value in methods.items() if name})
    return out


class Repo:
    """One repository. Commits are numbers until `flush` has written them."""
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ab2-"))
        self.path = self.dir / "harbor"
        self.path.mkdir()
        self.git("init", "-q", "--template=", ".")
        self.git("config", "core.fsync", "none")
        self.trees, self.parents, self.shas, self.tree_shas = {}, {}, {}, {}
        self.waiting, self.idle = [], queue.Queue()
        self.pool = ThreadPoolExecutor(3 * WORKERS)    # files and rows beside the tool
        self.children = [Child() for _ in range(WORKERS)]
        for one in self.children:
            self.idle.put(one)
        self.empty_db = self.dir / "empty.db"
        made = subprocess.run(
            [sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import "
             "ledger; ledger.Ledger.create(sys.argv[2], at='2032-01-01T00:00:00Z').close()",
             str(CORE), str(self.empty_db)], capture_output=True, timeout=LIMIT_S)
        assert made.returncode == 0, made.stderr.decode("utf-8", "replace")[-400:]
    def git(self, *args, data=None):
        run = subprocess.run(["git", "-C", str(self.path), *args], input=data, env=GIT_ENV,
                             capture_output=True, timeout=LIMIT_S)
        assert run.returncode == 0, "fixture: git %s: %s" % (args, run.stderr[-300:])
        return run.stdout.decode("utf-8")
    def commit(self, tree, *parents, hide=()):
        """A commit with exactly this tree; its baseline counts what the tree runs."""
        tree = {path: value if isinstance(value, tuple) else ("100644", value)
                for path, value in tree.items() if value is not None}
        counts = {}
        for name, result in results(tree).items():
            one = counts.setdefault(name[:name.index("tests/") + 5],
                                    {"ran": 0, "skipped": 0, "failed": 0})
            one["ran"] += 1
            one["skipped"] += result == "skipped"
        tree[BASELINE] = "100644", json.dumps({key: value for key, value in sorted(
            counts.items()) if key not in hide}).encode()
        number = len(self.trees) + 1
        self.trees[number], self.parents[number] = tree, parents
        when = b"harbor <harbor@example.invalid> %d +0000\n" % (1900000000 + 60 * number)
        out = [b"commit refs/heads/c%d\nmark :%d\nauthor " % (number, number), when,
               b"committer ", when, b"data 2\nc\n"]
        out += [b"%s :%d\n" % (word, one) for word, one in zip((b"from", b"merge"), parents)]
        out.append(b"deleteall\n")
        for path, (mode, data) in sorted(tree.items()):
            out.append(b"M %s inline %s\ndata %d\n" % (mode.encode(), path.encode(), len(data)))
            out += [data, b"\n"]
        self.waiting += [*out, b"\n"]
        return number
    def flush(self):
        if not self.waiting:
            return
        marks = self.dir / "marks"
        self.git("fast-import", "--quiet", "--force", "--import-marks-if-exists=%s" % marks,
                 "--export-marks=%s" % marks, data=b"".join(self.waiting))
        self.waiting = []
        self.shas = {int(line.split()[0][1:]): line.split()[1]
                     for line in marks.read_text().splitlines()}
        order = sorted(set(self.shas) - set(self.tree_shas))
        asked = "".join("%s^{tree}\n" % self.shas[one] for one in order).encode()
        for one, line in zip(order, self.git("cat-file", "--batch-check", data=asked).splitlines()):
            self.tree_shas[one] = line.split()[0]
    def database(self):
        return Path(shutil.copy(self.empty_db, Path(tempfile.mkdtemp(dir=self.dir)) / "control.db"))
    def tool(self, *args, fresh=False):
        args = [str(one) for one in args]
        if fresh:
            run = subprocess.run([sys.executable, "-B", str(TOOL), *args], env=ENV,
                                 capture_output=True, timeout=LIMIT_S)
            return run.returncode, run.stdout.decode("utf-8"), run.stderr.decode("utf-8")
        child = self.idle.get()
        try:
            return child.ask(args)
        finally:
            self.idle.put(child)
    def close(self):
        self.pool.shutdown()
        for one in self.children:
            one.close()
        shutil.rmtree(self.dir, onerror=lambda func, path, _info: (
            os.chmod(path, stat.S_IWRITE), func(path)))
LOOP = r"""
import contextlib, io, json, os, sys, traceback
tool, real = sys.argv[1], sys.stdout
sys.path.insert(0, os.path.dirname(tool))
program = compile(open(tool, encoding="utf-8").read(), tool, "exec")
for line in sys.stdin:
    out, err, code = io.StringIO(), io.StringIO(), 0
    sys.argv = [tool] + json.loads(line)
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            exec(program, {"__name__": "__main__", "__file__": tool})
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
        except BaseException:
            traceback.print_exc()
            code = 1
    real.write(json.dumps([code, out.getvalue(), err.getvalue()]) + "\n")
    real.flush()
"""

class Child:
    """One interpreter that runs the tool's file as a program, call after call."""
    def __init__(self):
        self.run = subprocess.Popen([sys.executable, "-B", "-c", LOOP, str(TOOL)], env=ENV,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    def ask(self, args):
        timer = threading.Timer(LIMIT_S, self.run.kill)
        timer.start()
        try:
            self.run.stdin.write(json.dumps(args).encode() + b"\n")
            self.run.stdin.flush()
            return tuple(json.loads(self.run.stdout.readline()))
        finally:
            timer.cancel()
    def close(self):
        self.run.communicate(timeout=LIMIT_S)

class Line:
    """An integration branch: base, head and the pull requests the host lists."""
    def __init__(self, repo, files=None, brought=False, base=None, **changes):
        self.repo, self.prs = repo, []
        if base is None:
            tree = {**base_files(), **(files or {})}
            if not brought:
                tree[MANIFEST] = manifest(**changes)
            base = repo.commit(tree)
        self.base = self.head = base
    def tree(self, at=None):
        return dict(self.repo.trees[at or self.head])
    def step(self, number, changes, rows=None, hide=()):
        tree = {**self.tree(), **changes}
        if rows is not None:
            tree[DECLARED % number] = json.dumps(rows).encode()
        return self.repo.commit(tree, self.head, hide=hide)
    def pr(self, number, changes, rows=None, hide=(), head=None):
        head = head or self.step(number, changes, rows, hide)
        self.head = self.repo.commit(self.tree(head), self.head, head, hide=hide)
        self.prs.append({"number": number, "head": head, "merge": self.head, "open": False})
        return self
    def push(self, changes, *more_parents):
        """A commit, or a home-made merge, that no pull request brought."""
        self.head = self.repo.commit({**self.tree(), **changes}, self.head, *more_parents)
        return self
    def admission(self):
        """The open pull request of the whole branch, with the host's trial merge."""
        self.prs.append({"number": 90, "head": self.head, "merge": self.base, "open": True})
        return self

def run(number, name, *attempts, start=5, jobs="one", at=None):
    """A workflow run: attempts are green, red, lost, running or red-cancelled."""
    return {"id": number, "name": name, "attempts": list(attempts), "start": start,
            "jobs": jobs, "at": at}
#: attempt -> status, conclusion, the test step's status and conclusion
HOST = {"green": ("completed", "success", "completed", "success"),
        "red": ("completed", "failure", "completed", "failure"),
        "red-cancelled": ("completed", "cancelled", "completed", "failure"),
        "lost": ("completed", "cancelled", "completed", "cancelled"),
        "running": ("in_progress", None, "in_progress", None)}

class Scene:
    """One sprint's evidence, honest until a test changes it."""
    def __init__(self, line, sprint="tide-1", first=9001, a=71):
        self.repo, self.base, self.head, self.sprint = line.repo, line.base, line.head, sprint
        self.prs = copy.deepcopy(line.prs)
        self.arms = {}
        for arm, one, at in (("reference", a, self.base), ("repeat", a + 1, self.base),
                             ("candidate", first, self.head)):
            self.arms[arm] = {"run_id": str(one), "attempt": 1, "at": at, "sha": None,
                              "tests": results(self.repo.trees[at]),
                              "outputs": {PLOT: b"[1, 2]", LOG: b"calm\n"}}
        self.runs = [run(first, VERIFY, "green"), run(first + 1, PINNED, "green")]
        self.pinned = {"run_id": first + 1, "run_attempt": 1, "conclusion": "success"}
        self.pin_base = self.base
        self.waived, self.alias, self.edits, self.args, self.fresh = [], None, [], (), False
    def b(self, number, attempt=1):
        self.arms["candidate"].update(run_id=str(number), attempt=attempt)
        return self
    def set(self, name, value, *arms, part="tests"):
        """One result (or output) of B or of the named arms; None takes it out."""
        for arm in arms or ("candidate",):
            self.arms[arm][part].pop(name, None)
            if value is not None:
                self.arms[arm][part][name] = value
        return self
    def output(self, path, data, *arms):
        return self.set(path, data, *arms, part="outputs")
    def host(self, *runs):
        self.runs = list(runs)
        return self
    def waive(self, *items, source="github:comment:31"):
        self.waived += [{"item": one, "source_id": source} for one in items]
        return self
    def edit(self, file, **changes):
        """Change keys of one attempt file after it was written."""
        self.edits.append((file, changes))
        return self
    def summary(self):
        left, right = self.repo.trees[self.pin_base], self.repo.trees[self.head]
        rows = ["%s\t%s" % ("M" if path in right else "D", path) for path in sorted(left)
                if re.match(r"(.*/)?tests/|docs/baseline/", path)
                and left[path] != right.get(path)]
        return ("### Existing test and baseline files changed (M) or deleted (D)\n```\n%s\n```\n"
                "### Files of the pinned check changed\n```\nnone\n```\n"
                % ("\n".join(rows) or "none"))
    def _host_files(self, folder):
        head, listed = self.repo.shas[self.head], []
        for one in self.runs:
            sha = self.repo.shas[one["at"]] if one["at"] else head
            for number, state in enumerate(one["attempts"], 1):
                status, conclusion, step_status, step_end = HOST[state]
                data = {"id": one["id"], "name": one["name"], "head_sha": sha,
                        "run_attempt": number, "status": status, "conclusion": conclusion,
                        "created_at": "2032-02-03T%02d:00:00Z" % one["start"],
                        "run_started_at": "2032-02-03T%02d:%02d:00Z" % (one["start"], number),
                        "event": "push", "path": ".github/workflows/x.yml"}
                test = {"name": STEPS.get(one["name"], "Work"), "status": step_status,
                        "conclusion": step_end, "number": 2}
                fine = dict(test, status="completed", conclusion="success")
                begin = dict(fine, name="Set up job", number=1)
                lists = {"one": [[begin, test]], "second": [[begin], [begin, test]],
                         "both": [[begin, fine], [begin, test]]}[one["jobs"]]
                jobs = [{"id": one["id"] * 100 + number * 10 + place, "run_id": one["id"],
                         "run_attempt": number, "head_sha": sha, "name": "job %d" % place,
                         "workflow_name": one["name"], "steps": steps,
                         "status": status if steps is lists[-1] else "completed",
                         "conclusion": conclusion if steps is lists[-1] else "success"}
                        for place, steps in enumerate(lists)]
                name = "%d-%d" % (one["id"], number)
                self._write(folder / (name + ".json"), data)
                self._write(folder / (name + "-jobs.json"),
                            {"total_count": len(jobs), "jobs": jobs})
            listed.append(data)
        for name, changes in self.edits:
            path = folder / (name + ".json")
            self._write(path, {**json.loads(path.read_text(encoding="utf-8")), **changes})
        return {"total_count": len(listed), "workflow_runs": listed}
    @staticmethod
    def _write(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)
    def _shared_state(self):
        """The state the arms share: taken by the product before A, put back (AB-1#9)."""
        state = self.dir / "shared-state"
        state.mkdir()
        (state / "ledger.txt").write_text("before A\n", encoding="utf-8")
        snapshot = self.dir / "shared-snapshot"
        # the record's name is the product's own (S4-O23 U-4)
        record = ab_files.record_path(
            {"path": str(state), "snapshot": str(snapshot)},
            {"reference": {"report": str(self.dir / "reference.json")}})
        ab_files.take_state(state, snapshot, self.repo.path, record)
        (state / "ledger.txt").write_text("A wrote here\n", encoding="utf-8")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        ab_files.restore_state(state, snapshot, self.repo.path, record)
        return {"path": str(state), "snapshot": str(snapshot)}

    def write(self):
        """Every file of the evidence; the path of the spec."""
        self.dir = Path(tempfile.mkdtemp(prefix="s-", dir=self.repo.dir))
        repo, trees = self.repo, self.repo.trees
        found, reports = trees[self.base].get(MANIFEST) or trees[self.head][MANIFEST], {}
        for arm, data in self.arms.items():
            folder = self.dir / ("out-" + arm)
            for path, content in {**data["outputs"], "unlisted.txt": b"-"}.items():
                (folder / path).parent.mkdir(parents=True, exist_ok=True)
                (folder / path).write_bytes(content)
            reports[arm] = {"report": self._write(self.dir / (arm + ".json"), {
                "run_id": data["run_id"], "attempt": data["attempt"],
                "sha": repo.shas[data["sha"] or data["at"]],
                "tree_sha": repo.tree_shas[data["at"]],
                "manifest_sha256": hashlib.sha256(found[1]).hexdigest(),
                "status": "complete", "tests": data["tests"], "outputs": str(folder)})}
        if self.alias:
            reports["reference"]["alias_of"] = self.alias
        (self.dir / "attempts").mkdir()
        pulls = [{"number": one["number"], "state": "open" if one["open"] else "closed",
                  "merged_at": None if one["open"] else "2032-02-02T00:00:00Z",
                  "merge_commit_sha": repo.shas[one["merge"]],
                  "head": {"sha": repo.shas[one["head"]], "ref": "step/%d" % one["number"]},
                  "base": {"ref": "main" if one["open"] else "trunk"}} for one in self.prs]
        pinned = {"head_sha": repo.shas[self.head], "summary": self.summary(), **self.pinned}
        return self._write(self.dir / "spec.json", {
            "sprint": self.sprint,
            "repo": {"path": str(repo.path), "base_ref": repo.shas[self.base],
                     "head_ref": repo.shas[self.head]},
            "admission": {"main_ref": repo.shas[self.base]},
            "shared_state": self._shared_state(),
            "host": {"runs": self._write(self.dir / "runs.json",
                                         self._host_files(self.dir / "attempts")),
                     "attempts": str(self.dir / "attempts"),
                     "pull_requests": self._write(self.dir / "pulls.json", pulls),
                     "pinned_summary": self._write(self.dir / "pinned.json", pinned)},
            "runs": reports, "waivers": self.waived})
    def go(self):
        """collect, then compare; what the sprint is told."""
        spec = self.write()
        self.record, out = self.dir / "record.json", self.dir / "verdict.json"
        done = self.repo.tool("collect", spec, "--out", self.record, fresh=self.fresh)
        if done[0] == 0:
            done = self.repo.tool("compare", self.record, "--json-out", out, *self.args,
                                  fresh=self.fresh)
        return Answer(done, out if out.is_file() else None)
    def store(self, database, verdict_id="V-1", *args):
        return Answer(self.repo.tool("store", self.record, "--state", database, "--verdict-id",
                                     verdict_id, *(args or self.args), fresh=self.fresh))

class Answer:
    """One command's answer: exit code, JSON, and the fields the tests read."""
    def __init__(self, done, written=None):
        (self.exit, stdout, stderr), self.data = done, {}
        #: The compare's brief, as the shipped command prints it (its
        #: Declarations section names each declared change).
        self.stdout = stdout
        if written is not None:
            self.data = json.loads(written.read_text(encoding="utf-8"))
        elif self.exit == 2 and stderr.strip():
            self.data = json.loads(stderr.strip().splitlines()[-1])
        elif stdout.strip().startswith("{"):
            self.data = json.loads(stdout)
        self.verdict = self.data.get("verdict") or ("REFUSED" if "refused" in self.data
                                                    else "CRASH")
        self.reason = self.data.get("refused") or self.data.get("reason")
        self.items = {key: value for key, value in (self.data.get("items") or {}).items()
                      if value != "same"}
        self.text = json.dumps(self.data, ensure_ascii=False) + stderr
    def __str__(self):
        return "exit %s, %s / %s, undeclared %s, missing %s, items %s, %s" % (
            self.exit, self.verdict, self.reason, self.data.get("undeclared"),
            self.data.get("missing_declared"), self.items,
            self.data.get("problems") or self.data.get("detail") or self.text[-300:])

def query(database, *questions):
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    try:
        return [[dict(one) for one in conn.execute(question)] for question in questions]
    finally:
        conn.close()

def rows(database, table):
    return query(database, "SELECT * FROM %s" % table)[0]

def sizes(database):
    return [found[0]["n"] for found in query(database, *(
        "SELECT COUNT(*) AS n FROM %s" % one
        for one in ("ab_runs", "ab_verdicts", "ab_items", "waivers", "events")))]
