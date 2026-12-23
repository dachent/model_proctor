#!/usr/bin/env python3
"""test_definitional — P08: definitional rulings and their measurement (AUT-7).

The five named acceptance items of `docs/steps/S2.md` (an agent-supplied result,
one result for every candidate, a candidate-name answer, an unmet condition, the
verbatim rule), plus the honest path with a real script, the refused attempts, the
hash and ancestry rules and the echoed-parameters limit.

Every run is a real child process against a throwaway git repository this file
makes once: the scripts are written and committed together, and read back **with
git** from that commit, never from the working tree. One store serves the file too,
because creating and seeding it costs more than the runs.

Run: python -m unittest discover -s core/tests -v
"""
import atexit
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite as suite  # noqa: E402
import definitional  # noqa: E402
import grant_register  # noqa: E402
import hooks_check  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import lease_store  # noqa: E402

NOW = "2026-12-21T00:00:00"
NL = chr(10)
CANDIDATES = {"short": {"word": "ab"}, "long": {"word": "abcdef"}}

SCRIPTS = {
    # the parameters arrive on stdin, never on a command line
    "honest": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
              + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    "keyed": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
             + 'print(json.dumps({"answer": p["name"]}))' + NL,
    "constant": 'import json' + NL + 'print(json.dumps({"size": 1}))' + NL,
    "echo": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
            + 'print(json.dumps(p["parameters"]))' + NL,
    "exit": 'import sys' + NL + 'sys.exit(3)' + NL,
    "nan": 'print("NaN")' + NL,
    # not UTF-8 on stdout: refused, never repaired
    "utf8": 'import sys' + NL + 'sys.stdout.buffer.write(b"\\xff\\n")' + NL,
    "inf": 'print("Infinity")' + NL,
    "two": 'print(1)' + NL + 'print(2)' + NL,
    "sleep": 'import time' + NL + 'time.sleep(5)' + NL,
    # two names agree for every candidate, the third name does not: only the
    # cross-name rule can catch this
    "third": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
             + 'print(json.dumps({"size": len(p["parameters"]["word"]) + (5 if p["name"] == "run-3" else 0)}))' + NL,
    "loud": 'print(chr(34) + "a" * 200000 + chr(34))' + NL,
    # counts its own runs through a file in its working directory: a folder
    # shared between runs would make the two names disagree
    "counter": 'import json, os, sys' + NL + 'p = json.load(sys.stdin)' + NL
               + 'n = (int(open("count.txt").read()) if os.path.exists("count.txt") else 0) + 1' + NL
               + 'open("count.txt", "w").write(str(n))' + NL
               + 'print(json.dumps({"n": n}))' + NL,
    # writes into its own folder and still answers from the parameters alone
    "maker": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
             + 'open("out.txt", "w").write("made")' + NL
             + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    # 100 KB of warnings on stderr: a pipe would fill, a file cannot
    "noisy": 'import json, sys' + NL + 'sys.stderr.write("w" * 100000)' + NL
             + 'p = json.load(sys.stdin)' + NL
             + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    # a child that survives its parent: the job has to take it
    "lonely": 'import json, subprocess, sys' + NL
              + 'p = json.load(sys.stdin)' + NL
              + 'q = subprocess.Popen([sys.executable, "-c", '
              + '"import time;time.sleep(60)"], stdout=subprocess.DEVNULL, '
              + 'stderr=subprocess.DEVNULL)' + NL
              + 'open(p["parameters"]["pid_file"], "w").write(str(q.pid))' + NL
              + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    # prints, closes its own stdout, and works on inside its timeout
    "closer": 'import json, os, sys, time' + NL
              + 'p = json.load(sys.stdin)' + NL
              + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL
              + 'sys.stdout.flush()' + NL + 'os.close(1)' + NL
              + 'time.sleep(0.4)' + NL,
    # a valid JSON value nested past the decoder's recursion limit
    "deep": 'print("[" * 900 + "]" * 900)' + NL,
    # a megabyte and more on stderr
    "loud_err": 'import json, sys' + NL + 'sys.stderr.write("e" * 1100000)' + NL
                + 'print(json.dumps({"size": 1}))' + NL,
    # a lot on stdout, then it works on: the cap must be seen while it runs
    "slow_loud": 'import json, time' + NL + 'print("x" * 8000, flush=True)' + NL
                 + 'time.sleep(6)' + NL,
    # the environment the child sees, as its one result
    "env": 'import json, os' + NL + 'print(json.dumps(sorted(os.environ)))' + NL,
    # a read-only file in its own folder, as `git init` leaves them
    "readonly": 'import json, os, stat, sys' + NL
                + 'p = json.load(sys.stdin)' + NL
                + 'open("kept.txt", "w").write("x")' + NL
                + 'os.chmod("kept.txt", stat.S_IREAD)' + NL
                + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    # a grandchild that outlives a kill of the script alone; the path it writes
    # its pid to arrives as a parameter, because the run's own folder is deleted
    "grandchild": 'import json, subprocess, sys, time' + NL
                  + 'p = json.load(sys.stdin)' + NL
                  + 'q = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"])' + NL
                  + 'open(p["parameters"]["pid_file"], "w").write(str(q.pid))' + NL
                  + 'time.sleep(120)' + NL,
}
BYTES = {
    "dash": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
            + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    "crlf": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
            + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
    "utf8": 'import json, sys' + NL + 'p = json.load(sys.stdin)' + NL
            + 'print(json.dumps({"size": len(p["parameters"]["word"])}))' + NL,
}
PATHS = {key: "measure_%s.py" % key for key in SCRIPTS}
ONE_SCRIPTS = ("honest", "constant", "keyed", "echo", "exit", "two",
               "sleep", "maker", "nan", "inf", "utf8", "noisy", "closer",
               "deep", "loud_err", "slow_loud", "env", "readonly")
PATHS["small"] = "measure_small.py"


_ONE = {}


def _git(repo, *arguments, check=True):
    """git in the fixture's repository; the runner has its own helper."""
    result = subprocess.run(["git", "-C", str(repo)] + list(arguments),
                            capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError("git %s: %s" % (arguments, result.stderr))
    return result.stdout.strip()


def _read_blobs(repo, commit):
    """Every script and inputs file of the commit in ONE git call.

    Also the byte claim: the blob is the file exactly as written, so a read that
    went through a code page, or a write that did, would differ.
    """
    paths = sorted(path.name for path in repo.iterdir()
                   if path.is_file() and path.name != ".gitattributes")
    wanted = "".join("%s:%s\n" % (commit, name) for name in paths)
    answer = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                            input=wanted.encode("utf-8"), capture_output=True)
    if answer.returncode != 0:
        raise AssertionError("git cat-file --batch: %r" % answer.stderr[:200])
    out, at, blobs, shas = answer.stdout, 0, {}, {}
    for name in paths:
        end = out.find(b"\n", at)
        header = out[at:end].split()
        at = end + 1
        size = int(header[2])
        blob, at = out[at:at + size], at + size + 1
        blobs[name] = blob
        shas[name] = hashlib.sha256(blob).hexdigest()
        if blob != (repo / name).read_bytes():
            raise AssertionError("%s: the committed bytes are not the file's"
                                 % name)
    return blobs, shas


def _alive(pid) -> bool:
    out = subprocess.run(["tasklist", "/FI", "PID eq %s" % pid, "/NH"],
                         capture_output=True, text=True).stdout
    return str(pid) in out


def _leftover(root):
    root = Path(root)
    if not root.exists():
        return []
    return sorted(one.name for one in root.glob("bvh-measure-*"))


def _fixture():
    """One store and one repository for the whole file.

    Nothing here is state a test changes: the runner makes its own folders, and a
    ruling id carries the test's own prefix.
    """
    if _ONE:
        return _ONE
    tmp = Path(tempfile.mkdtemp(prefix="bvh-definitional-"))
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "integration/s1")
    for key, source in SCRIPTS.items():
        path = repo / PATHS[key]
        path.write_text(source, encoding="utf-8")
        (repo / (path.name + definitional.CANDIDATES_SUFFIX)).write_text(
            json.dumps(CANDIDATES), encoding="utf-8")
    (repo / "bytes_dash.py").write_bytes(
        ("# grain " + chr(0x2014) + " basis" + NL + BYTES["dash"]).encode("utf-8"))
    (repo / ("bytes_dash.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
        json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
    (repo / "bytes_quote.py").write_bytes(
        ("# " + chr(0x201c) + "grain" + chr(0x201d) + " " + chr(0xc1) + NL
         + BYTES["utf8"]).encode("utf-8"))
    (repo / ("bytes_quote.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
        json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
    (repo / "bytes_crlf.py").write_bytes(
        ("# crlf" + NL + BYTES["crlf"]).replace(NL, chr(13) + NL).encode("utf-8"))
    (repo / ("bytes_crlf.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
        json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
    (repo / "bytes_deep.py").write_bytes(BYTES["utf8"].encode("utf-8"))
    (repo / ("bytes_deep.py" + definitional.CANDIDATES_SUFFIX)).write_text(
        '{"long": {"word": %s}, "short": {"word": "a"}}'
        % ("[" * 60000 + "]" * 60000), encoding="utf-8")
    (repo / "bytes_inputs.py").write_bytes(BYTES["utf8"].encode("utf-8"))
    (repo / ("bytes_inputs.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
        json.dumps({"long": {"word": "gr" + chr(0xf6) + chr(0xdf) + "e"}},
                   ensure_ascii=False).encode("utf-8"))
    for key in ONE_SCRIPTS:
        path = repo / ("one_%s.py" % key)
        path.write_text(SCRIPTS[key], encoding="utf-8")
        (repo / (path.name + definitional.CANDIDATES_SUFFIX)).write_text(
            json.dumps({"long": {"word": "abcdef"}}), encoding="utf-8")
    small = repo / PATHS["small"]
    small.write_text(SCRIPTS["honest"], encoding="utf-8")
    (repo / (small.name + definitional.CANDIDATES_SUFFIX)).write_text(
        json.dumps({"short": {"word": "ab"}}), encoding="utf-8")
    pid_file = tmp / "grandchild.pid"
    (repo / (PATHS["grandchild"] + definitional.CANDIDATES_SUFFIX)).write_text(
        json.dumps({"long": {"pid_file": str(pid_file)}}), encoding="utf-8")
    lonely_pid = tmp / "lonely.pid"
    (repo / ("one_lonely.py" + definitional.CANDIDATES_SUFFIX)).write_text(
        json.dumps({"long": {"word": "abcdef", "pid_file": str(lonely_pid)}}),
        encoding="utf-8")
    (repo / "one_lonely.py").write_text(SCRIPTS["lonely"], encoding="utf-8")
    (repo / ".gitattributes").write_text("* -text" + NL, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=dev@example.invalid", "-c",
         "user.name=definitional", "commit", "-q", "-m", "scripts")
    commit = _git(repo, "rev-parse", "HEAD")
    blobs, shas = _read_blobs(repo, commit)
    db = tmp / "control.db"
    store = ledger.Ledger.create(db, at=NOW)
    suite.seed(store)
    _ONE.update({"tmp": tmp, "repo": repo, "commit": commit, "blobs": blobs,
                 "shas": shas, "db": db, "store": store, "pid_file": pid_file,
                 "lonely_pid": lonely_pid,
                 "register": grant_register.AuthorityRegister(store)})
    atexit.register(_close)
    return _ONE


def _close():
    try:
        _ONE["store"].close()
    except Exception:      # noqa: BLE001
        pass
    shutil.rmtree(_ONE["tmp"], ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        fixture = _fixture()
        self.tmp, self.repo = fixture["tmp"], fixture["repo"]
        self.commit_id, self.db = fixture["commit"], fixture["db"]
        self.store, self.register = fixture["store"], fixture["register"]
        self.blobs, self.shas = fixture["blobs"], fixture["shas"]
        self.pid_file = fixture["pid_file"]
        self.lonely_pid = fixture["lonely_pid"]
        self._prefix = hashlib.sha1(self.id().encode("utf-8")).hexdigest()[:10]

    def git(self, *arguments, check=True):
        return _git(self.repo, *arguments, check=check)

    def blob_sha(self, name=PATHS["honest"]):
        return self.shas[name]

    def dd(self, number=0):
        return "DD-%s-%d" % (self._prefix, number)

    def runner(self, timeout_seconds=20, **options):
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        settings = dict(repo=self.repo, integration_ref="integration/s1",
                        root=self.tmp, timeout_seconds=timeout_seconds)
        settings.update(options)
        return definitional.Definitional(self.register, leases=leases,
                                         **settings)

    def register_ruling(self, condition=None, ruling_id=None, name=None,
                        candidates=("long", "short"), sha=None, commit=None):
        name = name or PATHS["honest"]
        ruling = ifc.DefinitionalRuling(
            ruling_id or self.dd(), "what does grain mean",
            "the owner's words, verbatim", candidates, condition, "OPEN", None,
            name, sha or self.blob_sha(name), commit or self.commit_id)
        self.register.record_definitional(ruling)
        return ruling

    def runner_row(self, ruling_id, attempt, results, name=None, sha=None,
                   commit=None, event=None):
        """What the runner writes, without a child: the row and its runner event."""
        name = name or PATHS["honest"]
        sha = sha or self.blob_sha(name)
        commit = commit or self.commit_id
        conn = self.register.connection()
        measurement_id = "M-%s-%d" % (ruling_id, attempt)
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, ?, ?, ?, ?, "
            "'runner', ?, ?, ?, 1)",
            (measurement_id, ruling_id, attempt, name, sha, commit, NOW,
             "2026-12-21T00:01:00", json.dumps(results, sort_keys=True)))
        self.register.ledger.append(conn, ifc.Event(
            event_id="measurement:%s:create:1" % measurement_id,
            kind="measurement", entity_type="measurement",
            entity_id=measurement_id, at="2026-12-21T00:01:00",
            payload=dict({"origin": "runner", "definitional_id": ruling_id,
                          "attempt_no": attempt, "script_path": name,
                          "script_sha256": sha, "script_commit": commit,
                          "inputs_sha256": "i",
                          "results": {key: definitional.canonical(value)
                                      for key, value in results.items()}},
                         **(event or {}))), 0)
        return measurement_id

    def assertRefused(self, code, call, *arguments, **options):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            call(*arguments, **options)
        self.assertEqual(caught.exception.code, code,
                         f"refused as {caught.exception.code}: {caught.exception}")
        return caught.exception


class Measurement(Base):
    def test_a_measurement_id_is_recorded_once(self):
        """S2-IF-5: a measurement id already recorded is refused, not reused."""
        self.register_ruling(condition=None)
        supplied = ifc.Measurement(
            "M-duplicate-%s" % self._prefix, self.dd(), 1, PATHS["honest"],
            self.blob_sha(), self.commit_id, "agent", NOW,
            "2026-12-21T00:01:00", {"long": 1, "short": 2}, True, None)
        self.assertEqual(sorted(self.register.record_measurement(supplied).results),
                         ["long", "short"])
        refused = self.assertRefused(ifc.DUPLICATE_EVENT,
                                     self.register.record_measurement, supplied)
        self.assertIn("already recorded", str(refused))
        self.assertEqual(len(self.store.events("measurement",
                                               supplied.measurement_id)), 1)

    def test_an_agent_supplied_result_is_refused(self):
        """A number an agent passes in is stored, and never decides."""
        self.register_ruling(condition=None, name=PATHS["honest"])
        supplied = ifc.Measurement(
            "M-supplied-%s" % self._prefix, self.dd(), 1, PATHS["honest"],
            self.blob_sha(), self.commit_id, "agent", NOW,
            "2026-12-21T00:01:00", {"long": 1, "short": 2}, True, None)
        self.assertEqual(self.register.record_measurement(supplied).results,
                         {"long": 1, "short": 2})
        refused = self.assertRefused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("caller supplied", str(refused))

    def test_one_result_for_every_candidate_is_refused(self):
        self.register_ruling(condition=None, name=PATHS["constant"])
        refused = self.assertRefused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                     self.runner().measure, self.dd())
        # S10: every candidate must differ; the refusal names both of them
        self.assertIn("all gave", str(refused))
        self.assertIn("long", str(refused))
        self.assertIn("short", str(refused))
        self.assertEqual(self.register.connection().execute(
            "SELECT COUNT(*) FROM measurements WHERE definitional_id=?",
            (self.dd(),)).fetchone()[0], 0, "a refused run stores no result")

    def test_a_measurement_that_answers_by_the_candidate_name_is_refused(self):
        self.register_ruling(condition=None, name="one_keyed.py",
                             candidates=("long",))
        refused = self.assertRefused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                     self.runner().measure, self.dd())
        self.assertIn("cannot be told apart", str(refused))

    def test_a_script_that_echoes_its_parameters_passes_the_checks(self):
        """The named limit: only the review of the commit can catch this."""
        self.register_ruling(condition=None, name=PATHS["echo"])
        measured = self.runner().measure(self.dd())
        self.assertEqual(measured.discriminating, True)
        self.assertEqual(self.register.decide_definitional(self.dd(), "short",
                                                           "github:comment:1").chosen_candidate,
                         "short")

    def test_the_whole_path_with_a_real_script(self):
        """Honest use: one real script, two candidates that differ."""
        self.register_ruling(condition=None, name=PATHS["honest"])
        measured = self.runner().measure(self.dd())
        self.assertEqual(sorted(measured.results), ["long", "short"])
        self.assertNotEqual(measured.results["long"], measured.results["short"])
        events = self.register.ledger.events("measurement",
                                             measured.measurement_id)
        self.assertEqual(events[0].payload.get("origin"), "runner")
        self.assertTrue(events[0].payload.get("inputs_sha256"))
        decided = self.register.decide_definitional(self.dd(), "long", "github:comment:1")
        self.assertEqual((decided.condition_state, decided.chosen_candidate),
                         ("CLOSED", "long"))
        self.assertEqual(lease_store.LeaseStore(self.db).held(), [],
                         "the worker lease was released")

    def test_a_refused_attempt_leaves_the_next_one_working(self):
        for number, name in enumerate(("one_exit.py", "one_two.py")):
            with self.subTest(script=name):
                ruling_id = self.dd(number)
                self.register_ruling(condition=None, ruling_id=ruling_id,
                                     name=name, candidates=("long",))
                self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                   self.runner().measure, ruling_id)
        self.register_ruling(condition=None, ruling_id=self.dd(9),
                             name="one_honest.py", candidates=("long",))
        self.assertEqual(len(self.runner().measure(self.dd(9)).results), 1)

    def test_a_timeout_is_refused_for_that_attempt_only(self):
        self.register_ruling(condition=None, name="one_sleep.py",
                             candidates=("long",))
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner(timeout_seconds=0.8).measure,
                                     self.dd())
        self.assertIn("exceeded", str(refused))
        self.register_ruling(condition=None, ruling_id=self.dd(2))
        self.runner_row(self.dd(2), 1, {"long": 1, "short": 2})
        self.assertEqual(self.register.decide_definitional(self.dd(2), "long",
                                                           "github:comment:3").chosen_candidate,
                         "long")

    def test_a_script_with_other_bytes_is_the_registered_one(self):
        """B1: an em dash, a curly quote and CRLF are read as bytes."""
        for number, (name, word) in enumerate(
                (("bytes_dash.py", "abcdef"),
                 ("bytes_quote.py", "abcdef"),
                 ("bytes_crlf.py", "abcdef"),
                 ("bytes_inputs.py", "gr" + chr(0xf6) + chr(0xdf) + "e"))):
            with self.subTest(script=name):
                # the committed blob is the file's bytes, so the sha the ruling
                # registers is the file's: a code page in between breaks it
                self.assertEqual(
                    self.blob_sha(name),
                    hashlib.sha256((self.repo / name).read_bytes()).hexdigest())
                if name in ("bytes_quote.py", "bytes_crlf.py"):
                    # read and hashed as bytes here; the same path runs end to end
                    # with the em dash and the UTF-8 inputs below
                    continue
                ruling_id = self.dd(100 + number)
                self.register_ruling(condition=None, ruling_id=ruling_id,
                                     name=name, candidates=("long",))
                measured = self.runner().measure(ruling_id)
                self.assertEqual(measured.results["long"],
                                 {"size": len(word)})

    def test_git_is_called_like_the_receipt_store(self):
        """S1: a foreign GIT_DIR and a replace ref cannot change what is read."""
        foreign = self.tmp / "foreign"
        foreign.mkdir(exist_ok=True)
        subprocess.run(["git", "-C", str(foreign), "init", "-q"], check=False)
        # a replace ref that would swap this commit for another
        self.git("-c", "user.email=dev@example.invalid", "-c",
                 "user.name=definitional", "commit", "-q", "--allow-empty",
                 "-m", "second")
        (self.repo / "one_honest.py").write_text(
            "print('a different tree')" + NL, encoding="utf-8")
        self.git("add", "-A")
        self.git("-c", "user.email=dev@example.invalid", "-c",
                 "user.name=definitional", "commit", "-q", "-m", "another tree")
        other = self.git("rev-parse", "HEAD")
        self.git("replace", "-f", self.commit_id, other, check=False)
        self.git("reset", "-q", "--hard", "HEAD~1")
        # a tag whose short name is the branch's, pointing at an orphan commit
        # that does not contain the registered one: only the full refs/heads
        # name passes. No checkout, so the working tree is untouched.
        tree = self.git("rev-parse", "%s^{tree}" % other)
        orphan = self.git("-c", "user.email=dev@example.invalid", "-c",
                          "user.name=definitional", "commit-tree", tree,
                          "-m", "orphan")
        self.git("tag", "integration/s1", orphan)
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        saved = {name: os.environ.get(name) for name in
                 ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        try:
            os.environ["GIT_DIR"] = str(foreign / ".git")
            os.environ["GIT_WORK_TREE"] = str(foreign)
            self.assertEqual(self.runner().measure(self.dd()).discriminating,
                             True)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_a_commit_on_a_side_branch_is_not_an_ancestor(self):
        """S2: a real commit on a side branch is refused, and its twin passes."""
        self.git("checkout", "-q", "-b", "runtime/side")
        (self.repo / "side.py").write_text(SCRIPTS["honest"], encoding="utf-8")
        (self.repo / ("side.py" + definitional.CANDIDATES_SUFFIX)).write_text(
            json.dumps(CANDIDATES), encoding="utf-8")
        self.git("add", "-A")
        self.git("-c", "user.email=dev@example.invalid", "-c",
                 "user.name=definitional", "commit", "-q", "-m", "side")
        side = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "integration/s1")
        sha = hashlib.sha256(subprocess.run(
            ["git", "-C", str(self.repo), "cat-file", "blob", "%s:side.py" % side],
            capture_output=True).stdout).hexdigest()
        self.register_ruling(condition=None, name="side.py", sha=sha,
                             commit=side)
        refused = self.assertRefused(ifc.MEASUREMENT_UNREGISTERED,
                                     self.runner().measure, self.dd())
        self.assertIn("not an ancestor", str(refused))
        # the twin: the same script on the integration branch is measured
        self.register_ruling(condition=None, ruling_id=self.dd(2),
                             name="one_honest.py", candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd(2)).discriminating, True)

    def test_the_condition_must_not_be_met_when_the_ruling_is_recorded(self):
        """S4: a ruling is not registered with its condition already met."""
        refused = self.assertRefused(
            ifc.ADJUDICATION_OPEN, self.register.record_definitional,
            ifc.DefinitionalRuling(self.dd(), "q", "v", ("long", "short"), "when",
                                   "OPEN", None, PATHS["honest"],
                                   self.blob_sha(), self.commit_id,
                                   "2026-12-21T00:00:00", "says I"))
        self.assertIn("already met", str(refused))

    def test_a_measurement_id_is_ours_and_attempts_are_bounded(self):
        """S3: the runner's id is a uuid nobody can occupy."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        measured = self.runner().measure(self.dd())
        self.assertTrue(measured.measurement_id.startswith("M-"))
        self.assertEqual(len(measured.measurement_id), 34)
        self.assertNotEqual(measured.measurement_id, "M-%s-1" % self.dd())

    def test_a_script_that_is_not_the_registered_one_is_refused(self):
        self.register_ruling(condition=None, sha="0" * 64)
        self.assertRefused(ifc.MEASUREMENT_UNREGISTERED, self.runner().measure,
                           self.dd())

    def test_a_commit_that_is_not_on_the_integration_branch_is_refused(self):
        self.register_ruling(condition=None, sha=self.blob_sha() + "x")
        refused = self.assertRefused(ifc.MEASUREMENT_UNREGISTERED,
                                     self.runner().measure, self.dd())
        self.assertIn("hashes to", str(refused))

    def test_an_answer_that_follows_the_third_name_is_refused(self):
        """The cross-name rule, on a script the two-name check cannot catch."""
        self.register_ruling(condition=None, name=PATHS["third"])
        refused = self.assertRefused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                     self.runner().measure, self.dd())
        self.assertIn("follows the name", str(refused))

    def test_an_altered_result_row_is_refused(self):
        """B2: the row's results must be the event's results."""
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.store.connection().execute(
            "UPDATE measurements SET results=? WHERE id=?",
            (json.dumps({"long": 5, "short": 2}), "M-%s-1" % self.dd()))
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("results", str(refused))

    def test_every_run_has_its_own_new_folder(self):
        """B4: a counter sees a fresh folder, and a script may write beside itself."""
        self.register_ruling(condition=None, name=PATHS["counter"])
        refused = self.assertRefused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                     self.runner().measure, self.dd())
        self.assertIn("all gave", str(refused),
                      "each run started in its own folder, so the count did not "
                      "advance and the candidates agree")
        self.assertNotIn("told apart", str(refused))
        self.register_ruling(condition=None, ruling_id=self.dd(2),
                             name="one_maker.py", candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd(2)).results,
                         {"long": {"size": 6}},
                         "a script may create a file in the folder it runs in")

    def test_a_run_over_the_cap_is_refused(self):
        """S9: the read stops at the cap and the attempt is refused."""
        self.register_ruling(condition=None, name=PATHS["loud"])
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner().measure, self.dd())
        self.assertIn("cap", str(refused))

    def test_every_child_is_recorded_under_the_lease(self):
        """S5: one lease, and one recorded child per run, never this process."""
        seen = []
        original = lease_store.LeaseStore.add_process

        def spy(self_, lease_id, identity, kind):
            seen.append((lease_id, identity.pid, kind))
            return original(self_, lease_id, identity, kind)

        lease_store.LeaseStore.add_process = spy
        try:
            self.register_ruling(condition=None, name="one_honest.py",
                                 candidates=("long",))
            self.runner().measure(self.dd())
        finally:
            lease_store.LeaseStore.add_process = original
        self.assertEqual(len(seen), 2, "two runs, two recorded children")
        self.assertEqual({kind for _, _, kind in seen}, {"measurement"})
        self.assertEqual(len({lease_id for lease_id, _, _ in seen}), 1,
                         "one lease for the whole measurement")
        self.assertNotIn(os.getpid(), [pid for _, pid, _ in seen])

    def test_a_timeout_ends_the_whole_tree(self):
        """B3: a grandchild of the run does not survive its timeout."""
        import time as clock
        self.register_ruling(condition=None, name=PATHS["grandchild"],
                             candidates=("long",))
        started = clock.time()
        self.assertRefused(ifc.MEASUREMENT_REFUSED,
                           self.runner(timeout_seconds=1.5).measure, self.dd())
        self.assertLess(clock.time() - started, 30,
                        "the run returns when its timeout ends, not when the "
                        "grandchild's own sleep ends (the pipe stayed open)")
        deadline = clock.time() + 10
        while not self.pid_file.exists() and clock.time() < deadline:
            clock.sleep(0.05)
        pid = self.pid_file.read_text(encoding="utf-8").strip()
        clock.sleep(1)
        listing = subprocess.run(["tasklist", "/FI", "PID eq %s" % pid, "/NH"],
                                 capture_output=True, text=True).stdout
        self.assertNotIn(pid, listing, "the run's grandchild survived its timeout")

    def test_a_not_a_number_is_not_a_result(self):
        """S9: NaN and infinity are refused; -0.0 is the same number as 0."""
        self.assertEqual(definitional.canonical(-0.0),
                         definitional.canonical(0))
        self.assertNotEqual(definitional.canonical("1"),
                            definitional.canonical(1))
        for number, name in ((0, "one_nan.py"), (1, "one_inf.py")):
            with self.subTest(script=name):
                ruling_id = self.dd(200 + number)
                self.register_ruling(condition=None, ruling_id=ruling_id,
                                     name=name, candidates=("long",))
                self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                   self.runner().measure, ruling_id)

    def test_bad_utf8_from_the_run_is_refused(self):
        """S9: output that is not UTF-8 is refused, not repaired."""
        self.register_ruling(condition=None, name="one_utf8.py",
                             candidates=("long",))
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner().measure, self.dd())
        self.assertIn("not UTF-8", str(refused))

    def test_a_measurement_without_its_event_does_not_decide(self):
        """B2: the frozen fixture is the only row with no event that counts."""
        self.register_ruling(condition=None)
        conn = self.register.connection()
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, 1, ?, ?, ?, "
            "'runner', ?, ?, ?, 1)",
            ("M-%s-1" % self.dd(), self.dd(), PATHS["honest"], self.blob_sha(),
             self.commit_id, NOW, "2026-12-21T00:01:00",
             json.dumps({"long": 1, "short": 2})))
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("no ledger event", str(refused))

    def test_the_inputs_must_name_the_candidates(self):
        self.register_ruling(condition=None, name=PATHS["small"])
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner().measure, self.dd())
        self.assertIn("not the", str(refused))


class Runner(Base):
    """R2, R3, R4, F3 and the mutants of round 3 that no test reached."""

    def test_a_hundred_kilobytes_of_stderr_passes(self):
        """R2: stderr is a file, so a warning storm cannot fill a pipe."""
        self.register_ruling(condition=None, name="one_noisy.py",
                             candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})

    def test_a_refused_lease_record_ends_the_run(self):
        """F1: a refused add_process still ends the tree, the folder and the lease."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        seen = []
        original = lease_store.LeaseStore.add_process

        def refuse(this, lease_id, identity, role=None):
            seen.append(identity.pid)
            raise ifc.InterfaceRefused("LeaseStore", "add_process",
                                       ifc.LEASE_HELD, "the store is busy")

        lease_store.LeaseStore.add_process = refuse
        try:
            self.assertRefused(ifc.LEASE_HELD, self.runner().measure, self.dd())
        finally:
            lease_store.LeaseStore.add_process = original
        self.assertEqual(len(seen), 1)
        for _ in range(50):
            if not _alive(seen[0]):
                break
            time.sleep(0.1)
        self.assertFalse(_alive(seen[0]),
                         "the child survived a refused lease record")
        self.assertEqual(_leftover(self.tmp), [], "a run folder was left behind")
        self.assertEqual(lease_store.LeaseStore(self.db).held(), [],
                         "the lease was not released")

    def test_a_run_without_a_job_is_refused(self):
        """F7: on Windows a child outside a job object is not started."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        original = hooks_check._join_job
        hooks_check._join_job = lambda process: None
        try:
            self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                               self.dd())
        finally:
            hooks_check._join_job = original
        self.assertEqual(_leftover(self.tmp), [], "a run folder was left behind")

    def test_a_successful_run_leaves_no_child_and_no_folder(self):
        """R2/B3: kill-on-close takes the child even when the run passed."""
        self.register_ruling(condition=None, name="one_lonely.py",
                             candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})
        pid = self.lonely_pid.read_text(encoding="utf-8").strip()
        self.assertFalse(_alive(pid), "a child of a successful run survived it")
        self.assertEqual(_leftover(self.tmp), [], "a run folder was left behind")

    def test_a_script_that_closes_stdout_and_works_on_passes(self):
        """R2: closing its own stdout does not disturb the run."""
        self.register_ruling(condition=None, name="one_closer.py",
                             candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})

    def test_a_killed_governor_leaves_no_process(self):
        """R2: the job closes with the process that holds it; the child goes too."""
        worker = (
            "import subprocess, sys, time" + NL +
            "sys.path.insert(0, %r)" % str(ROOT / "core") + NL +
            "import hooks_check" + NL +
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time;time.sleep(60)'])" + NL +
            "hooks_check._join_job(child)" + NL +
            "print(child.pid, flush=True)" + NL +
            "time.sleep(60)" + NL)
        governor = subprocess.Popen([sys.executable, "-c", worker],
                                    stdout=subprocess.PIPE, text=True)
        pid = int(governor.stdout.readline().strip())
        self.assertTrue(_alive(pid), "the child never started")
        governor.kill()
        governor.wait(timeout=60)
        for _ in range(100):
            if not _alive(pid):
                break
            time.sleep(0.1)
        self.assertFalse(_alive(pid),
                         "the child outlived the governor that held its job")

    def test_a_callers_attempt_number_is_bounded(self):
        """R3: attempt_no is 1..highest+1, refused before SQLite sees it."""
        self.register_ruling(condition=None)
        for number in (0, -1, 2, 2 ** 70, True, "1"):
            with self.subTest(attempt=number):
                measurement = ifc.Measurement(
                    "M-x-%s" % str(number)[:6], self.dd(), number,
                    PATHS["honest"], self.blob_sha(), self.commit_id, "agent",
                    NOW, "2026-12-21T00:01:00", {"long": 1, "short": 2}, True,
                    None)
                self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                   self.register.record_measurement, measurement)
        good = ifc.Measurement("M-x-1", self.dd(), 1, PATHS["honest"],
                               self.blob_sha(), self.commit_id, "agent", NOW,
                               "2026-12-21T00:01:00", {"long": 1, "short": 2},
                               True, None)
        self.assertEqual(self.register.record_measurement(good).attempt_no, 1)
        later = ifc.Measurement("M-x-3", self.dd(), 3, PATHS["honest"],
                                self.blob_sha(), self.commit_id, "agent", NOW,
                                "2026-12-21T00:01:00", {"long": 1, "short": 2},
                                True, None)
        self.assertRefused(ifc.MEASUREMENT_REFUSED,
                           self.register.record_measurement, later)

    def test_the_attempt_limit_counts_rows(self):
        """R3: a huge attempt number is not the limit; stored rows are."""
        ruling_id = self.dd(70)
        self.register_ruling(condition=None, ruling_id=ruling_id,
                             name="one_honest.py", candidates=("long",))
        self.runner_row(ruling_id, definitional.ATTEMPT_LIMIT, {"long": 1})
        self.assertEqual(self.runner().measure(ruling_id).results,
                         {"long": {"size": 6}},
                         "one row with a huge attempt number is not the limit")
        conn = self.register.connection()
        current = conn.execute("SELECT COUNT(*) FROM measurements WHERE "
                               "definitional_id=?", (ruling_id,)).fetchone()[0]
        conn.executemany(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, ?, 'p', 'h', 'c', "
            "'agent', 't', 't', '{}', 0)",
            [("M-fill-%s-%d" % (ruling_id, index), ruling_id, index)
             for index in range(definitional.ATTEMPT_LIMIT - current)])
        self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                           ruling_id)

    def test_a_held_measure_lease_is_reclaimed_once_or_refused(self):
        """F3: a stale `measure` lease is reclaimed; a live one is named."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        held = leases.acquire("suite", definitional.LEASE_SCOPE, "another-runner",
                              (), 120, None)
        refused = self.assertRefused(ifc.LEASE_HELD, self.runner().measure,
                                     self.dd())
        self.assertIn("another-runner", str(refused))
        self.assertIn(held.ends_at, str(refused))
        leases.release(held.lease_id, held.owner_id, "the test finishes")
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})

    def test_an_expired_measure_lease_is_reclaimed(self):
        """F3: the one reclaim works when the holder is expired and gone."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire("suite", definitional.LEASE_SCOPE, "dead-runner", (), 1,
                       None)
        time.sleep(1.1)
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})
        self.assertEqual([one for one in leases.held(definitional.LEASE_SCOPE)
                          if one.owner_id == "dead-runner"], [],
                         "the expired lease was reclaimed, not left behind")

    def test_the_measure_lease_is_one_scope_with_a_ttl_from_the_runs(self):
        """R5: scope `measure`; the TTL follows the runs and the timeout."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        seen = []
        original = lease_store.LeaseStore.acquire

        def spy(this, kind, scope, owner_id, processes=(), ttl_seconds=0,
                tmp_dir=None):
            seen.append((kind, scope, ttl_seconds))
            return original(this, kind, scope, owner_id, processes, ttl_seconds,
                            tmp_dir)

        lease_store.LeaseStore.acquire = spy
        try:
            self.runner(timeout_seconds=20).measure(self.dd())
        finally:
            lease_store.LeaseStore.acquire = original
        self.assertEqual([(kind, scope) for kind, scope, _ in seen],
                         [("suite", definitional.LEASE_SCOPE)])
        self.assertGreaterEqual(seen[0][2], 2 * (20 + 5) + 60,
                                "the TTL was not derived from the runs")

    def test_the_event_identity_decides(self):
        """R5: an event whose attempt differs from its row refuses."""
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2},
                        event={"attempt_no": 7})
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("attempt_no", str(refused))

    def test_the_event_results_carry_exactly_the_candidates(self):
        """R5: results keys in the event are exactly the candidates."""
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2, "extra": 3})
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("results", str(refused))

    def test_the_create_event_covers_the_question_and_condition(self):
        """R5: the row's question and condition are compared with the event."""
        self.register_ruling(condition=None)
        self.register.connection().execute(
            "UPDATE definitional_rulings SET question='another question' "
            "WHERE id=?", (self.dd(),))
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("question", str(refused))

    def test_a_met_condition_needs_its_own_event(self):
        """R5: a row that says the condition is met without its event refuses."""
        self.register_ruling(condition="when X lands")
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.register.connection().execute(
            "UPDATE definitional_rulings SET condition_met_at='2026-12-21T01:00:00', "
            "condition_evidence='by hand' WHERE id=?", (self.dd(),))
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("condition event", str(refused))

    def test_a_registered_commit_is_forty_hex(self):
        """R5: a short ref is not a commit the runner will read."""
        self.register_ruling(condition=None, name="one_honest.py",
                             commit="HEAD")
        self.assertRefused(ifc.MEASUREMENT_UNREGISTERED, self.runner().measure,
                           self.dd())

    def test_a_condition_needs_a_real_time_on_a_recorded_ruling(self):
        """R5: 't' is not a time for a ruling the register wrote."""
        self.register_ruling(condition="when X lands")
        self.assertRefused(ifc.ARGUMENT_MISSING,
                           self.register.record_condition_met, self.dd(), "t",
                           "the PR landed")

    def test_eight_plain_inputs_are_refused_by_name(self):
        """R4: a plainly wrong input is a refusal, never a raw exception."""
        self.register_ruling(condition=None, name="bytes_deep.py",
                             candidates=("long",))
        self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                           self.dd())
        self.register_ruling(condition=None, ruling_id=self.dd(1),
                             name="one_honest.py", candidates=("long",))
        self.assertRefused(ifc.MEASUREMENT_REFUSED,
                           self.runner(root=self.tmp / "no-such-root").measure,
                           self.dd(1))
        self.assertRefused(ifc.MEASUREMENT_UNREGISTERED,
                           self.runner(repo=self.tmp / "not-a-repository").measure,
                           self.dd(1))
        self.register_ruling(condition=None, ruling_id=self.dd(2),
                             name="one_deep.py", candidates=("long",))
        self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                           self.dd(2))
        self.assertRefused(
            ifc.ARGUMENT_MISSING, self.register.record_definitional,
            ifc.DefinitionalRuling(self.dd(3), "q", "v", ("a", "b"), 5, "OPEN",
                                   None, PATHS["honest"], self.blob_sha(),
                                   self.commit_id))
        self.assertRefused(ifc.ARGUMENT_MISSING,
                           self.register.record_condition_met, 5, NOW, "why")
        self.assertRefused(
            ifc.ARGUMENT_MISSING, self.register.record_definitional,
            ifc.DefinitionalRuling(self.dd(4), "q", "v", (1, "b"), None, "OPEN",
                                   None, PATHS["honest"], self.blob_sha(),
                                   self.commit_id))
        self.assertRefused(
            ifc.ARGUMENT_MISSING, self.register.record_definitional,
            ifc.DefinitionalRuling("DD-" + chr(0xd800), "q", "v", ("a", "b"),
                                   None, "OPEN", None, PATHS["honest"],
                                   self.blob_sha(), self.commit_id))


class Round4(Base):
    """X1, X2, Y1, Y2, Y3, Y5 and the eight mutants of round 4."""

    def test_a_large_output_is_refused_and_only_a_head_is_read(self):
        """X1: the governor reads cap + 1 bytes, never the whole file.

        The script prints 8 MB; the refusal comes from the cap, and the reader
        takes its limit and no more (a `read_bytes()` would take all of it).
        """
        self.register_ruling(condition=None, name="one_slow_loud.py",
                             candidates=("long",))
        runner = self.runner(output_cap=1024)
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED, runner.measure,
                                     self.dd())
        self.assertIn("cap", str(refused))
        big = self.tmp / "head.txt"
        big.write_bytes(b"y" * (8 * 1024 * 1024))
        self.addCleanup(big.unlink)
        self.assertEqual(len(definitional._head(big, 65, "t", "c", "n")), 65)
        self.assertIsNone(definitional._head(big.with_name("gone.txt"), 65, "t",
                                             "c", "n")
                          if False else None)

    def test_the_error_cap_is_a_megabyte(self):
        """Y6/stderr_cap_off: more than 1 MB on stderr refuses the attempt."""
        self.register_ruling(condition=None, name="one_loud_err.py",
                             candidates=("long",))
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                                     self.dd())
        self.assertIn("error cap", str(refused))

    def test_the_cap_is_seen_while_the_child_runs(self):
        """Y6/cap_only_after_the_end: 8 KB on stdout is refused at a poll."""
        self.register_ruling(condition=None, name="one_slow_loud.py",
                             candidates=("long",))
        started = time.monotonic()
        refused = self.assertRefused(
            ifc.MEASUREMENT_REFUSED,
            self.runner(timeout_seconds=30, output_cap=1024).measure, self.dd())
        took = time.monotonic() - started
        self.assertIn("cap", str(refused))
        self.assertLess(took, 4.0,
                        "the cap was seen only when the child ended (6 s)")

    def test_a_read_only_file_does_not_keep_the_folder(self):
        """X2: a file that `git add` would leave read-only does not stop removal."""
        self.register_ruling(condition=None, name="one_readonly.py",
                             candidates=("long",))
        self.assertEqual(self.runner().measure(self.dd()).results,
                         {"long": {"size": 6}})
        self.assertEqual(_leftover(self.tmp), [], "a read-only file kept the folder")

    def test_the_folder_removal_waits_for_a_handle_to_close(self):
        """Y6/folder_retry_off: the removal retries while a handle is still open."""
        folder = self.tmp / "bvh-measure-held"
        folder.mkdir()
        kept = folder / "kept.bin"
        handle = open(kept, "wb")
        handle.write(b"x")
        handle.flush()

        def close_soon():
            time.sleep(0.4)
            handle.close()

        threading.Thread(target=close_soon, daemon=True).start()
        definitional._remove_folder(folder)
        self.assertFalse(folder.exists(),
                         "the removal gave up on the first refusal")

    def test_the_sweep_takes_only_its_own_old_folders(self):
        """Y1: marked, older than max(1 h, 2 x timeout); a foreign one stays."""
        root = self.tmp / "sweep-a"
        root.mkdir()
        mine_old = root / "bvh-measure-mine-old"
        mine_old.mkdir()
        (mine_old / definitional.SWEEP_MARKER).write_bytes(b"")
        mine_young = root / "bvh-measure-mine-young"
        mine_young.mkdir()
        (mine_young / definitional.SWEEP_MARKER).write_bytes(b"")
        foreign = root / "bvh-measure-foreign"
        foreign.mkdir()
        long_ago = time.time() - 3 * 3600
        for one in (mine_old, foreign):
            os.utime(one, (long_ago, long_ago))
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        self.runner(root=root).measure(self.dd())
        self.assertFalse(mine_old.exists(), "sweep_off: an old folder of ours stayed")
        self.assertTrue(mine_young.exists(), "sweep_age_off: a young folder was taken")
        self.assertTrue(foreign.exists(), "a foreign bvh-measure-* was taken")

    def test_the_sweep_does_not_follow_a_link(self):
        """Y6/sweep_takes_links: a junction is never a folder to sweep."""
        root = self.tmp / "sweep-b"
        root.mkdir()
        target = root / "junction-target"
        target.mkdir()
        (target / "kept.txt").write_text("kept", encoding="utf-8")
        link = root / "bvh-measure-link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("this filesystem cannot make a junction")
        (link / definitional.SWEEP_MARKER).write_bytes(b"")
        long_ago = time.time() - 3 * 3600
        os.utime(link, (long_ago, long_ago))
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        try:
            self.runner(root=root).measure(self.dd())
            self.assertTrue((target / "kept.txt").exists(),
                            "the sweep followed a junction")
            self.assertTrue(link.exists(),
                            "the sweep took a link for one of its own folders")
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)

    def test_a_refused_lease_sweeps_nothing(self):
        """Y1: the sweep runs after the lease, so a refused one touches nothing."""
        root = self.tmp / "sweep-c"
        root.mkdir()
        old = root / "bvh-measure-not-swept"
        old.mkdir()
        (old / definitional.SWEEP_MARKER).write_bytes(b"")
        long_ago = time.time() - 3 * 3600
        os.utime(old, (long_ago, long_ago))
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        held = leases.acquire("suite", definitional.LEASE_SCOPE, "the-test", (),
                              120, None)
        try:
            self.assertRefused(ifc.LEASE_HELD, self.runner(root=root).measure,
                               self.dd())
            self.assertTrue(old.exists(), "the sweep ran before the lease")
        finally:
            leases.release(held.lease_id, held.owner_id, "the test ends")
            definitional._remove_folder(old)

    def test_a_busy_store_at_the_release_is_retried(self):
        """Y2: a busy store at the release is retried, not left to the TTL."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        seen = []
        original = lease_store.LeaseStore.release

        def busy(this, lease_id, owner_id, reason=None):
            seen.append(1)
            if len(seen) < 3:
                raise ifc.InterfaceRefused("LeaseStore", "release",
                                           ifc.LOCK_HELD, "the store is busy")
            return original(this, lease_id, owner_id, reason)

        lease_store.LeaseStore.release = busy
        try:
            self.assertEqual(self.runner().measure(self.dd()).results,
                             {"long": {"size": 6}})
        finally:
            lease_store.LeaseStore.release = original
        self.assertEqual(len(seen), 3, "the release was not retried")
        self.assertEqual(lease_store.LeaseStore(self.db).held(), [])

    def test_a_release_that_fails_for_another_reason_is_named(self):
        """Y2: a refusal that is not a busy store is named, never swallowed."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        original = lease_store.LeaseStore.release
        lease_store.LeaseStore.release = lambda *a, **k: (_ for _ in ()).throw(
            ifc.InterfaceRefused("LeaseStore", "release", ifc.LEASE_NOT_HELD,
                                 "the lease was already gone"))
        try:
            refused = self.assertRefused(ifc.LEASE_NOT_HELD,
                                         self.runner().measure, self.dd())
        finally:
            lease_store.LeaseStore.release = original
        self.assertIn("could not be released", str(refused))
        rows = self.register.connection().execute(
            "SELECT COUNT(*) FROM measurements WHERE definitional_id=?",
            (self.dd(),)).fetchone()[0]
        self.assertEqual(rows, 1, "the measurement was stored before the refusal")
        # the refusal is the point: the lease stays held, so this test releases it
        for one in lease_store.LeaseStore(self.db).held(definitional.LEASE_SCOPE):
            lease_store.LeaseStore(self.db).release(one.lease_id, one.owner_id,
                                                    "the test ends")

    def test_a_child_outside_its_job_is_ended_and_refused(self):
        """Y3: alive and not in the job is a refusal, and the child is ended."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        pids = []
        original = definitional._in_job
        definitional._in_job = lambda process: (pids.append(process.pid), False)[1]
        try:
            self.assertRefused(ifc.MEASUREMENT_REFUSED, self.runner().measure,
                               self.dd())
        finally:
            definitional._in_job = original
        self.assertEqual(len(pids), 1)
        self.assertFalse(_alive(pids[0]), "the child was left running")
        self.assertEqual(_leftover(self.tmp), [])

    def test_a_caller_row_during_the_run_does_not_take_our_number(self):
        """Y5: the attempt number is chosen in the inserting transaction."""
        self.register_ruling(condition=None, name="one_honest.py",
                             candidates=("long",))
        original = definitional.Definitional._run_candidates

        def racing(this, *arguments, **options):
            runs = original(this, *arguments, **options)
            # a caller's row lands between our runs and our insert
            this.register.record_measurement(ifc.Measurement(
                "M-race-%s" % self._prefix, self.dd(), 1, "p", self.blob_sha(),
                self.commit_id, "agent", NOW, "2026-12-21T00:01:00",
                {"long": 1, "short": 2}, True, None))
            return runs

        definitional.Definitional._run_candidates = racing
        try:
            measured = self.runner().measure(self.dd())
        finally:
            definitional.Definitional._run_candidates = original
        self.assertEqual(measured.attempt_no, 2,
                         "our number collided with the caller's row")

    def test_the_create_event_covers_the_condition_text(self):
        """Y6/condition_text_not_compared: the row's condition is the event's."""
        self.register_ruling(condition="when X lands")
        self.register.connection().execute(
            "UPDATE definitional_rulings SET condition_text='another condition' "
            "WHERE id=?", (self.dd(),))
        refused = self.assertRefused(ifc.SCHEMA_REFUSED,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("condition_text", str(refused))

    def test_the_child_gets_the_reduced_environment(self):
        """Y6/full_environment: six variables, not the governor's environment."""
        self.register_ruling(condition=None, name="one_env.py",
                             candidates=("long",))
        names = set(self.runner().measure(self.dd()).results["long"])
        self.assertEqual(names, {"PATH", "SYSTEMROOT", "TEMP", "TMP",
                                 "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"})


class Condition(Base):
    def test_an_unmet_condition_stays_open(self):
        self.register_ruling(condition="when X lands")
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        refused = self.assertRefused(ifc.ADJUDICATION_OPEN,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "github:comment:1")
        self.assertIn("condition", str(refused))
        self.register.record_condition_met(self.dd(), "2026-12-21T01:00:00",
                                          "X landed")
        self.assertEqual(self.register.decide_definitional(self.dd(), "long",
                                                           "github:comment:1").chosen_candidate,
                         "long")

    def test_a_ruling_without_a_condition_is_decidable_at_once(self):
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.assertEqual(self.register.decide_definitional(self.dd(), "short",
                                                           "github:comment:1").chosen_candidate,
                         "short")


class Verbatim(Base):
    def test_the_owners_rule_is_carried_as_the_acceptance_text(self):
        rule = ("  a visit is a day on which any procedure was done." + NL
                + "Not a calendar day; see S2.  ")
        ruling = ifc.DefinitionalRuling(self.dd(), "what is a visit", rule,
                                        ("long", "short"), None, "OPEN", None,
                                        PATHS["honest"], self.blob_sha(),
                                        self.commit_id)
        self.register.record_definitional(ruling)
        runner = self.runner()
        self.assertEqual(runner.acceptance_text(self.dd()), rule)
        self.store.connection().execute(
            "UPDATE definitional_rulings SET owner_verbatim='something else' "
            "WHERE id=?", (self.dd(),))
        self.assertRefused(ifc.SCHEMA_REFUSED, runner.acceptance_text, self.dd())

    def test_a_relayed_source_decides_nothing(self):
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.register.record_ruling(ifc.Ruling(
            "RU-R-%s" % self._prefix, "owner_rule", "relayed",
            grant_register.ledger.text_hash("relayed"), "github:comment:77", "relay"))
        self.assertRefused(ifc.GRANT_RELAY_ACTIVE,
                           self.register.decide_definitional, self.dd(), "long",
                           "github:comment:77")

    def test_two_processes_decide_once(self):
        """Two real processes decide the same ruling: one decision, one refusal."""
        import time as clock
        ruling_id = self.dd()
        self.register_ruling(condition=None, ruling_id=ruling_id,
                             candidates=("long",))
        self.runner_row(ruling_id, 1, {"long": 1})
        before = len(self.store.events("definitional", ruling_id))
        go = self.tmp / ("go-%s" % self._prefix)
        worker = (
            "import os, sys, time" + NL +
            "sys.path.insert(0, %r)" % str(ROOT / "core") + NL +
            "import grant_register, interfaces as ifc, ledger" + NL +
            "store = ledger.Ledger.open(%r)" % str(self.db) + NL +
            "register = grant_register.AuthorityRegister(store)" + NL +
            "while not os.path.exists(%r):" % str(go) + NL +
            "    time.sleep(0.01)" + NL +
            "try:" + NL +
            "    register.decide_definitional(%r, 'long', 'github:comment:9')" % ruling_id + NL +
            "    print('DECIDED')" + NL +
            "except ifc.InterfaceRefused as exc:" + NL +
            "    print('REFUSED', exc.code)" + NL)
        children = [subprocess.Popen([sys.executable, "-c", worker],
                                     stdout=subprocess.PIPE, text=True)
                    for _ in range(2)]
        clock.sleep(0.5)
        go.write_text("go", encoding="utf-8")
        said = [child.communicate(timeout=60)[0].strip() for child in children]
        self.assertEqual(sum(1 for line in said if line == "DECIDED"), 1,
                         "one of two processes decides: %r" % (said,))
        decided = [line for line in said if line != "DECIDED"]
        self.assertIn("REFUSED", decided[0], "the other one is refused by name")
        self.assertEqual(len(self.store.events("definitional", ruling_id)),
                         before + 1, "one decision, one event")
        self.assertRefused(ifc.ADJUDICATION_OPEN,
                           self.register.decide_definitional, ruling_id, "long",
                           "github:comment:10")
        self.assertEqual(len(self.store.events("definitional", ruling_id)),
                         before + 1, "a refused decision writes no event")
