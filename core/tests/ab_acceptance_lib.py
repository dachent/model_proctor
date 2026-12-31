#!/usr/bin/env python3
"""Fixtures of the sprint A/B acceptance tests: a repository, its evidence, the command.

Nothing here imports the tool. `Shop` writes one small git repository with
`git fast-import` (no work tree, no global config); a `Line` is one integration
branch in it; `Evidence` holds the files of one sprint exactly as README.md
describes them; `Outcome` is what the command line answered. The project in the
repository is invented.
"""
import hashlib
import json
import os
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


def _core():
    if os.environ.get("AB_CORE"):
        return Path(os.environ["AB_CORE"]).resolve()
    for folder in (HERE.parent, *HERE.parents):
        for found in (folder, folder / "core"):
            if (found / "sprint_ab.py").is_file():
                return found
    raise RuntimeError("core/sprint_ab.py not found; set AB_CORE")


CORE = _core()
TOOL = CORE / "sprint_ab.py"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))
import ab_files as _ab_files  # noqa: E402 - the record path, one function
import sprint_ab as _sprint_ab  # noqa: E402 - the helpers AB-1#9 asks for
JOBS = int(os.environ.get("AB_JOBS") or 4)
TIMEOUT = 300
ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
GIT_ENV = dict(ENV, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_NO_REPLACE_OBJECTS="1")

CI, PINNED = "CI", "Pinned check"
STEPS = {CI: "Suite matrix",
         PINNED: "Suites on main's list, then main's baseline floor"}
MANIFEST, DERIVED = "docs/ab/manifest.json", "docs/ab/derived.json"
BASELINE = "docs/baseline/baseline.json"
R1, R3 = "replay/r1.json", "replay/r3.bin"

BASKET = "pear/tests/test_basket.py"
CRATE = "pear/tests/test_crate.py"
LABEL = "pear/tests/test_label.py"
PLATFORM = "pear/tests/test_platform.py"
PRESS = "plum/tests/test_press.py"
HELPER, OLD_HELPER = "pear/tests/helper.py", "pear/tests/helper_old.py"
PICTURE, TEXT = "pear/tests/data/label.bin", "pear/tests/data/label.json"
SOURCE = "src/basket.py"


def tests(owner, *names, note=""):
    """The source of one test file."""
    body = "".join("    def %s(self):\n        pass\n\n" % name for name in names)
    return "import unittest\n\n\nclass %s(unittest.TestCase):\n%s%s" % (
        owner, body, "# %s\n" % note if note else "")


FILES = {
    BASKET: tests("Basket", "test_add", "test_weigh"),
    CRATE: tests("Crate", "test_open", "test_close"),
    LABEL: tests("Label", "test_print"),
    PLATFORM: tests("Platform", "test_everywhere", "test_posix_only"),
    PRESS: tests("Press", "test_squeeze"),
    HELPER: "WEIGHT = 1\n",
    OLD_HELPER: "OLD = 1\n",
    PICTURE: b"\x89PIC\x00\xff\xfe\x81\x01",
    TEXT: '{"label": 1}\n',
    SOURCE: "def add():\n    return 1\n",
}


def manifest(**changes):
    """docs/ab/manifest.json; `None` as a value takes the key out."""
    data = {"schema": "bvh.ab.manifest/1", "suites": ["pear/tests", "plum/tests"],
            "workflows": [CI, PINNED], "test_steps": dict(STEPS),
            "commands": ["python -m unittest discover -s <suite>"],
            "outputs": [R1, R3]}
    data.update(changes)
    return json.dumps({k: v for k, v in data.items() if v is not None}, indent=2) + "\n"


def ids_of(tree):
    """Every test id of a tree, read from its source, in file order."""
    out = []
    for path in sorted(tree):
        if re.search(r"(^|/)tests/(.*/)?test_[^/]*\.py$", path):
            owner = ""
            for line in tree[path].decode("utf-8").splitlines():
                if line.startswith("class "):
                    owner = line[6:].split("(")[0]
                elif line.startswith("    def test_"):
                    out.append("%s::%s.%s" % (path, owner, line[8:].split("(")[0]))
    return out


def _bytes(value):
    return value if isinstance(value, bytes) else value.encode("utf-8")


def git(repo, *args):
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                         env=GIT_ENV, timeout=TIMEOUT)
    if run.returncode:
        raise AssertionError("fixture: git %s: %s" % (args, run.stderr.decode("utf-8", "replace")))
    return run.stdout.decode("utf-8")


def _unlock(func, path, _info):
    os.chmod(path, stat.S_IWRITE)
    func(path)


class Shop:
    """One repository for all sprints: every sprint is a branch, nothing is copied."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ab-acc-"))
        self.repo = self.dir / "orchard"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "--template=", ".")
        self.trees, self.tree_shas, self.marks, self.count = {}, {}, {}, 0
        self.pool = ThreadPoolExecutor(JOBS)
        self.lock = threading.Lock()
        self.writer = subprocess.Popen(
            ["git", "-C", str(self.repo), "fast-import", "--quiet", "--force"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=GIT_ENV)
        self.control = self.dir / "control.db"
        made = subprocess.run(
            [sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
             "import ledger; ledger.Ledger.create(sys.argv[2], at='2026-01-01T00:00:00Z').close()",
             str(CORE), str(self.control)], capture_output=True, text=True, timeout=TIMEOUT)
        if made.returncode:
            raise AssertionError("fixture: no control.db: %s" % made.stderr[-400:])

    def close(self):
        self.pool.shutdown()
        self.writer.stdin.close()
        self.writer.wait(TIMEOUT)
        self.writer.stdout.close()
        shutil.rmtree(self.dir, onerror=_unlock)

    def folder(self, name="e"):
        return Path(tempfile.mkdtemp(prefix=name + "-", dir=self.dir))

    def database(self):
        """A fresh control.db made by the repository's own code."""
        return Path(shutil.copy(self.control, self.folder("db") / "control.db"))

    def _say(self, *parts):
        for part in parts:
            self.writer.stdin.write(_bytes(part))

    def commit(self, tree, *parents, message="work", baseline=True):
        """One commit holding exactly `tree`; docs/baseline is counted from it."""
        tree = {path: _bytes(text) for path, text in tree.items() if text is not None}
        if baseline:
            suites = {}
            for one in ids_of(tree):
                suite = one.split("/tests/")[0] + "/tests"
                suites[suite] = suites.get(suite, 0) + 1
            tree[BASELINE] = _bytes(json.dumps(
                {suite: {"ran": ran, "skipped": 0, "failed": 0}
                 for suite, ran in sorted(suites.items())}, indent=2) + "\n")
        self.count += 1
        when = "orchard <orchard@example.invalid> %d +0000\n" % (1700000000 + 60 * self.count)
        text = _bytes("%s (%d)\n" % (message, self.count))
        self._say("commit refs/heads/c%d\nmark :%d\nauthor %scommitter %sdata %d\n"
                  % (self.count, self.count, when, when, len(text)), text, "\n")
        for word, parent in zip(("from", "merge", "merge"), parents):
            self._say("%s :%d\n" % (word, self.marks[parent]))
        self._say("deleteall\n")
        for path, data in sorted(tree.items()):
            self._say("M 100644 inline %s\ndata %d\n" % (path, len(data)), data, "\n")
        self._say("\nget-mark :%d\n" % self.count)
        self.writer.stdin.flush()
        sha = self.writer.stdout.readline().decode("ascii").strip()
        self.trees[sha], self.marks[sha] = tree, self.count
        return sha

    def flush(self):
        self._say("checkpoint\nprogress ready\n")
        self.writer.stdin.flush()
        while self.writer.stdout.readline().strip() != b"progress ready":
            pass

    def tree_sha(self, sha):
        if sha not in self.tree_shas:
            self.tree_shas[sha] = git(self.repo, "rev-parse", sha + "^{tree}").strip()
        return self.tree_shas[sha]

    def replace(self, sha, other):
        self._say("reset refs/replace/%s\nfrom :%d\n\n" % (sha, self.marks[other]))

    def line(self, files=None, **changes):
        """A new integration branch on its own base; `files` alters the base tree."""
        tree = {**FILES, MANIFEST: manifest(**changes),
                DERIVED: json.dumps({"paths": ["docs/generated.md"]}),
                "docs/generated.md": "1\n", **(files or {})}
        return Line(self, self.commit(tree, message="base"))


class Line:
    """An integration branch: its base, its head, and the pull requests of the host."""

    def __init__(self, shop, base, prs=()):
        self.shop, self.base, self.head, self.prs = shop, base, base, list(prs)

    def tree(self, sha=None):
        return dict(self.shop.trees[sha or self.head])

    def branch(self, number, changes, rows=None, on=None):
        """The head commit of a step branch, with its declaration file if it has rows."""
        tree = {**self.tree(on), **changes}
        if rows is not None:
            tree["docs/ab/declarations/%d.json" % number] = json.dumps(rows, indent=2) + "\n"
        return self.shop.commit(tree, on or self.head, message="step %d" % number)

    def merge(self, head, on=None):
        """A merge commit with `head`'s tree, as a branch that was up to date gives."""
        return self.shop.commit(self.tree(head), on or self.head, head, message="merge")

    def listed(self, number, head, merge, merged=True):
        """One entry of GET /repos/{owner}/{repo}/pulls?state=all."""
        when = "2026-01-02T03:04:05Z"
        self.prs.insert(0, {
            "number": number, "state": "closed" if merged else "open", "title": "Step %d" % number,
            "created_at": when, "updated_at": when, "closed_at": when if merged else None,
            "merged_at": when if merged else None, "merge_commit_sha": merge,
            "head": {"ref": "step/%d" % number, "sha": head},
            "base": {"ref": "integration/s1", "sha": self.base}, "draft": False})

    def pr(self, number, changes, rows=None, head=None):
        head = head or self.branch(number, changes, rows)
        self.head = self.merge(head)
        self.listed(number, head, self.head)
        return self

    def push(self, changes):
        """A commit straight on the branch, outside every pull request."""
        self.head = self.shop.commit({**self.tree(), **changes}, self.head, message="direct")
        return self

    def twin(self):
        """The same branch again, to go another way from its head."""
        twin = Line(self.shop, self.base, self.prs)
        twin.head = self.head
        return twin

    def next(self):
        """The next sprint: it starts at this head and the host still lists all PRs."""
        return Line(self.shop, self.head, self.prs)


# --- what the host sends ---------------------------------------------------------

#: state -> (status, conclusion, job there, status and conclusion of the test step)
STATES = {
    "success": ("completed", "success", True, "completed", "success"),
    "failure": ("completed", "failure", True, "completed", "failure"),
    "later step failed": ("completed", "failure", True, "completed", "success"),
    "setup failed": ("completed", "failure", True, "completed", "skipped"),
    "cancelled": ("completed", "cancelled", True, "completed", "cancelled"),
    "timed out": ("completed", "timed_out", True, "completed", "cancelled"),
    "startup failure": ("completed", "startup_failure", False, None, None),
    "null": ("completed", None, True, "in_progress", None),
    "running": ("in_progress", None, True, "in_progress", None),
    "skipped": ("completed", "skipped", True, "completed", "skipped"),
    "success, no test step": ("completed", "success", True, "completed", "skipped"),
}


def host_run(number, workflow, *states, start=0, sha=None):
    """One workflow run with its attempts, in the words of `STATES`."""
    return {"id": number, "name": workflow, "states": list(states), "start": start, "sha": sha}


def _run_json(run, attempt, sha):
    status, conclusion = STATES[run["states"][attempt - 1]][:2]
    url = "https://api.github.example/repos/orchard/orchard/actions/runs/%d" % run["id"]
    started = "2026-01-03T%02d:%02d:00Z" % (run["start"], attempt)
    return {"id": run["id"], "name": run["name"], "head_branch": "integration/s1",
            "head_sha": sha, "path": ".github/workflows/%s.yml" % (
                "pinned-check" if run["name"] == PINNED else "ci"),
            "run_number": run["id"] % 1000,
            "event": "pull_request_target" if run["name"] == PINNED else "pull_request",
            "status": status, "conclusion": conclusion, "workflow_id": len(run["name"]),
            "url": url, "pull_requests": [],
            "created_at": "2026-01-03T%02d:00:00Z" % run["start"],
            "updated_at": started, "run_attempt": attempt, "run_started_at": started,
            "jobs_url": url + "/jobs",
            "previous_attempt_url": "%s/attempts/%d" % (url, attempt - 1) if attempt > 1 else None}


def _jobs_json(run, attempt, sha):
    status, conclusion, there, step_status, step_conclusion = STATES[run["states"][attempt - 1]]
    if not there:
        return {"total_count": 0, "jobs": []}
    after = {"success": "success"}.get(conclusion, "skipped")
    steps = [("Set up job", "completed", "success"),
             ("Run actions/checkout@v4", "completed",
              "failure" if run["states"][attempt - 1] == "setup failed" else "success"),
             (STEPS.get(run["name"], "Lint"), step_status, step_conclusion),
             ("Real install into temp dirs, then required files must exist there", "completed",
              "failure" if run["states"][attempt - 1] == "later step failed" else after),
             ("Post Run actions/checkout@v4", "completed", "skipped"),
             ("Complete job", "completed", "success")]
    return {"total_count": 1, "jobs": [{
        "id": run["id"] * 10 + attempt, "run_id": run["id"], "workflow_name": run["name"],
        "head_branch": "integration/s1", "run_attempt": attempt, "head_sha": sha,
        "status": status, "conclusion": conclusion,
        "name": "pinned-check" if run["name"] == PINNED else "suites",
        "labels": ["windows-latest"],
        "steps": [{"name": name, "status": one, "conclusion": two, "number": number,
                   "started_at": None, "completed_at": None}
                  for number, (name, one, two) in enumerate(steps, 1)]}]}


# --- one sprint's evidence ---------------------------------------------------------


def _output(family, verdict="PASS", status="pass"):
    """One whole replay output, the shape core/replay_suite.judge_output accepts."""
    case = {"case_id": family + "-wide-arms", "path": family + "-wide-arms.jsonl",
            "family": family, "status": status, "rows": 9, "sha256": "d" * 64,
            "owner_step": "S7a", "detail": ""}
    document = {"schema": "bvh.replay.output/1", "family": family,
                "corpus_sha256": "c" * 64, "verdict": verdict,
                "owner_step": "S7a",
                "counts": {"pass": 1 if status == "pass" else 0, "fail": 0,
                           "not_measured": 0},
                "quiet_cases": 1, "cases": [case], "sidecars": []}
    return (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")


class Evidence:
    """Honest evidence for base..head of a line; a test changes what it is about.

    `a`, `r` and `b` are the three run reports with `outputs` as {path: bytes}.
    """

    def __init__(self, line, sprint="s1", run=7001):
        self.shop, self.line, self.base, self.head = line.shop, line, line.base, line.head
        outputs = {R1: _output("R1"), R3: _output("R3")}
        found = [sha for sha in (line.base, line.head) if MANIFEST in line.tree(sha)]
        self.manifest_sha = self.sha256(line.tree(found[0])[MANIFEST]) if found else "0" * 64
        self.a = self.report(run - 2000, line.base, outputs)
        self.r = self.report(run - 1999, line.base, outputs)
        self.b = self.report(run, line.head, outputs)
        self.runs = [host_run(run, CI, "success", start=2),
                     host_run(run + 1000, PINNED, "success", start=1)]
        self.lost_files, self.total, self.env = [], None, {}
        self.pinned = {"run_id": run + 1000, "run_attempt": 1, "head_sha": line.head,
                       "conclusion": "success", "summary": None}
        self.alias = None
        # S4-O15: the folder the run records land in is the folder the take's
        # record must land in too, so it is chosen before the state is taken
        self.dir = self.shop.folder()
        self.spec = {"sprint": sprint,
                     "repo": {"path": str(self.shop.repo), "base_ref": line.base,
                              "head_ref": line.head},
                     "admission": {"main_ref": line.base},
                     "shared_state": self.shared_state()}

    def shared_state(self):
        """The state the arms share, taken by before_a and put back by before_b.

        The product's own acts (AB-1#9): the take writes the marker inside the
        snapshot, a change the way A leaves one, the restore writes its record,
        and the spec names only the folder and the snapshot.
        """
        folder = self.shop.folder()
        self.dir = folder
        state = folder / "shared-state"
        state.mkdir()
        (state / "ledger.txt").write_text("before A\n", encoding="utf-8")
        snapshot = folder / "shared-snapshot"
        # S4-O15 B-4: what was taken is recorded beside the run records (the
        # folder the reference arm's report lands in), not only in the snapshot;
        # the name is the product's own (S4-O23 U-4)
        record = _ab_files.record_path(
            {"path": str(state), "snapshot": str(snapshot)},
            {"reference": {"report": str(folder / "report-reference.json")}})
        _sprint_ab.take_state(state, snapshot, self.shop.repo, record)
        (state / "ledger.txt").write_text("A wrote here\n", encoding="utf-8")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        _sprint_ab.restore_state(state, snapshot, self.shop.repo, record)
        return {"path": str(state), "snapshot": str(snapshot)}

    @staticmethod
    def sha256(data):
        return hashlib.sha256(data).hexdigest()

    def report(self, run, sha, outputs):
        return {"run_id": str(run), "attempt": 1, "sha": sha, "tree_sha": None,
                "manifest_sha256": self.manifest_sha, "status": "complete",
                "tests": {one: "pass" for one in ids_of(self.line.tree(sha))},
                "outputs": dict(outputs)}

    def set(self, name, result, arms="b"):
        """One test's result in the named arms; None takes it out of the report."""
        for arm in arms:
            data = getattr(self, arm)["tests"]
            if result is None:
                data.pop(name)
            else:
                data[name] = result
        return self

    def output(self, path, data, arms="b"):
        for arm in arms:
            if data is None:
                getattr(self, arm)["outputs"].pop(path)
            else:
                getattr(self, arm)["outputs"][path] = data
        return self

    def waive(self, *items, source="github:comment:4711"):
        self.spec.setdefault("waivers", []).extend(
            {"item": item, "source_id": source} for item in items)
        return self

    def host(self, *runs):
        self.runs = list(runs)
        return self

    def _write(self, name, data):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        return str(path)

    def summary(self):
        """What the pinned check appends to its step summary, by its own command."""
        changed = git(self.shop.repo, "diff", "--no-renames", "--diff-filter=MD", "--name-status",
                      "%s...%s" % (self.base, self.head), "--", "tests/*", "*/tests/*",
                      "docs/baseline/*").rstrip("\n")
        return ("### Existing test and baseline files changed (M) or deleted (D)\n```\n%s\n```\n"
                "### Files of the pinned check changed\n```\nnone\n```\n" % (changed or "none"))

    def write(self):
        """All files on disk; the path of the spec."""
        reports = {}
        for arm, data in (("reference", self.a), ("repeat", self.r), ("candidate", self.b)):
            data = dict(data)
            if isinstance(data.get("outputs"), dict):
                folder = self.dir / ("out-" + arm)
                folder.mkdir()
                for path, content in data["outputs"].items():
                    (folder / path).parent.mkdir(parents=True, exist_ok=True)
                    (folder / path).write_bytes(content)
                data["outputs"] = str(folder)
            if "tree_sha" in data and data["tree_sha"] is None:
                data["tree_sha"] = self.shop.tree_sha(data.get("sha") or self.head)
            reports[arm] = {"report": self._write("report-%s.json" % arm, data)}
        if self.alias:
            reports["reference"]["alias_of"] = self.alias
        listed = [_run_json(run, len(run["states"]), run["sha"] or self.head) for run in self.runs]
        host = {"runs": self._write("runs.json", {
                    "total_count": self.total or len(listed), "workflow_runs": listed}),
                "attempts": str(self.dir / "attempts"),
                "pull_requests": self._write("pulls.json", self.line.prs)}
        (self.dir / "attempts").mkdir()
        for run in self.runs:
            for attempt in range(1, len(run["states"]) + 1):
                name = "%d-%d" % (run["id"], attempt)
                sha = run["sha"] or self.head
                for file, data in ((name + ".json", _run_json(run, attempt, sha)),
                                   (name + "-jobs.json", _jobs_json(run, attempt, sha))):
                    if file not in self.lost_files:
                        self._write("attempts/" + file, data)
        if self.pinned is not None:
            pinned = dict(self.pinned)
            pinned["summary"] = pinned["summary"] or self.summary()
            host["pinned_summary"] = self._write("pinned.json", pinned)
        self.spec["host"] = host
        self.spec["runs"] = reports
        return self._write("spec.json", self.spec)

    # -- the command line

    def collect(self):
        self.record = self.dir / "record.json"
        return tool("collect", self.write(), "--out", self.record, env=self.env)

    def compare(self, record=None):
        out = self.dir / ("verdict-%s.json" % Path(record or "own").stem)
        if out.exists():
            out.unlink()
        return tool("compare", record or self.record, "--json-out", out, env=self.env, read=out)

    def go(self):
        """collect, then compare: what the sprint is told."""
        done = self.collect()
        return done if done.exit else self.compare()

    def store(self, database, verdict_id="V-1", record=None):
        return tool("store", record or self.record, "--state", database,
                    "--verdict-id", verdict_id, env=self.env)


class Outcome:
    """The answer of one command: its exit code and the JSON it printed or wrote."""

    def __init__(self, exit_code, stdout, stderr, written):
        self.exit, self.stdout, self.stderr = exit_code, stdout, stderr
        self.json = written
        if self.json is None:
            for text in (stdout, *reversed(stderr.splitlines())):   # warnings may come first
                try:
                    self.json = json.loads(text)
                    break
                except ValueError:
                    pass
        data = self.json if isinstance(self.json, dict) else {}
        self.refused = exit_code == 2 and "refused" in data
        self.verdict = "REFUSED" if self.refused else data.get("verdict") or "CRASH"
        self.reason = data.get("refused") if self.refused else data.get("reason")
        self.items = data.get("items") or {}
        self.undeclared = data.get("undeclared") or []
        self.missing_declared = data.get("missing_declared") or []
        self.text = "%s\n%s\n%s" % (stdout, stderr, json.dumps(data, ensure_ascii=False))

    def __str__(self):
        moved = {k: v for k, v in self.items.items() if v != "same"}
        return "%s / %s, exit %s, undeclared %s, missing %s, items %s, %s" % (
            self.verdict, self.reason, self.exit, self.undeclared, self.missing_declared,
            moved, (self.json or {}).get("problems") or self.stderr[-300:]
            if isinstance(self.json, dict) else self.stderr[-300:])


def command(*args):
    return [sys.executable, "-B", str(TOOL), *map(str, args)]


def tool(*args, env=None, read=None):
    run = subprocess.run(command(*args), capture_output=True, timeout=TIMEOUT,
                         env={**ENV, **(env or {})})
    written = None
    if read is not None and Path(read).is_file():
        written = json.loads(Path(read).read_text(encoding="utf-8"))
    return Outcome(run.returncode, run.stdout.decode("utf-8", "replace"),
                   run.stderr.decode("utf-8", "replace"), written)


def rows(database, query, *values):
    """Rows of the control.db, as dictionaries."""
    conn = sqlite3.connect("file:%s?mode=ro" % Path(database).as_posix(), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(query, values)]
    finally:
        conn.close()


def sizes(database):
    """How many rows each A/B table and the event chain hold."""
    return {table: rows(database, "SELECT COUNT(*) AS n FROM %s" % table)[0]["n"]
            for table in ("ab_runs", "ab_verdicts", "ab_items", "waivers", "events")}


_SHOP = []


def shop():
    if not _SHOP:
        _SHOP.append(Shop())
    return _SHOP[0]


def close_shop():
    while _SHOP:
        _SHOP.pop().close()
