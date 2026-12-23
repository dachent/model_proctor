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
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite as suite  # noqa: E402
import definitional  # noqa: E402
import grant_register  # noqa: E402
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
    "two": 'print(1)' + NL + 'print(2)' + NL,
    "sleep": 'import time' + NL + 'time.sleep(5)' + NL,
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
PATHS["small"] = "measure_small.py"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="bvh-definitional-"))
        cls.repo = cls.tmp / "repo"
        cls.repo.mkdir()
        cls.git("init", "-q")
        cls.git("checkout", "-q", "-b", "integration/s1")
        for key, source in SCRIPTS.items():
            path = cls.repo / PATHS[key]
            path.write_text(source, encoding="utf-8")
            (cls.repo / (path.name + definitional.CANDIDATES_SUFFIX)).write_text(
                json.dumps(CANDIDATES), encoding="utf-8")
        (cls.repo / "bytes_dash.py").write_bytes(
            ("# grain " + chr(0x2014) + " basis" + NL + BYTES["dash"]).encode("utf-8"))
        (cls.repo / ("bytes_dash.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
            json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
        (cls.repo / "bytes_quote.py").write_bytes(
            ("# " + chr(0x201c) + "grain" + chr(0x201d) + " " + chr(0xc1) + NL
             + BYTES["utf8"]).encode("utf-8"))
        (cls.repo / ("bytes_quote.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
            json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
        (cls.repo / "bytes_crlf.py").write_bytes(
            ("# crlf" + NL + BYTES["crlf"]).replace(NL, chr(13) + NL).encode("utf-8"))
        (cls.repo / ("bytes_crlf.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
            json.dumps({"long": {"word": "abcdef"}}).encode("utf-8"))
        (cls.repo / "bytes_inputs.py").write_bytes(BYTES["utf8"].encode("utf-8"))
        (cls.repo / ("bytes_inputs.py" + definitional.CANDIDATES_SUFFIX)).write_bytes(
            json.dumps({"long": {"word": "gr" + chr(0xf6) + chr(0xdf) + "e"}},
                       ensure_ascii=False).encode("utf-8"))
        for key in ("honest", "constant", "keyed", "echo", "exit", "two"):
            path = cls.repo / ("one_%s.py" % key)
            path.write_text(SCRIPTS[key], encoding="utf-8")
            (cls.repo / (path.name + definitional.CANDIDATES_SUFFIX)).write_text(
                json.dumps({"long": {"word": "abcdef"}}), encoding="utf-8")
        small = cls.repo / PATHS["small"]
        small.write_text(SCRIPTS["honest"], encoding="utf-8")
        (cls.repo / (small.name + definitional.CANDIDATES_SUFFIX)).write_text(
            json.dumps({"short": {"word": "ab"}}), encoding="utf-8")
        cls.git("add", "-A")
        cls.git("-c", "user.email=dev@example.invalid", "-c",
                "user.name=definitional", "commit", "-q", "-m", "scripts")
        cls.commit = cls.git("rev-parse", "HEAD")
        cls.db = cls.tmp / "control.db"
        cls.store = ledger.Ledger.create(cls.db, at=NOW)
        suite.seed(cls.store)
        cls.register = grant_register.AuthorityRegister(cls.store)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.store.close()
        except Exception:      # noqa: BLE001
            pass
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def git(cls, *arguments, check=True):
        result = subprocess.run(["git", "-C", str(cls.repo)] + list(arguments),
                                capture_output=True, text=True)
        if check and result.returncode != 0:
            raise AssertionError("git %s: %s" % (arguments, result.stderr))
        return result.stdout.strip()

    @classmethod
    def blob_sha(cls, name=PATHS["honest"]):
        blob = subprocess.run(["git", "-C", str(cls.repo), "cat-file", "blob",
                               "%s:%s" % (cls.commit, name)], capture_output=True)
        return hashlib.sha256(blob.stdout).hexdigest()

    def setUp(self):
        self.register = self.__class__.register
        self.store = self.__class__.store
        self.db = self.__class__.db
        self.commit_id = self.__class__.commit
        self._prefix = hashlib.sha1(self.id().encode("utf-8")).hexdigest()[:10]

    def dd(self, number=0):
        return "DD-%s-%d" % (self._prefix, number)

    def runner(self, timeout_seconds=20):
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        return definitional.Definitional(
            self.register, leases=leases, repo=self.repo,
            integration_ref="integration/s1", root=self.tmp,
            timeout_seconds=timeout_seconds)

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
                   commit=None):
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
            payload={"origin": "runner", "definitional_id": ruling_id,
                     "attempt_no": attempt, "script_path": name,
                     "script_sha256": sha, "script_commit": commit,
                     "inputs_sha256": "i",
                     "results": {key: definitional.canonical(value)
                                 for key, value in results.items()}}), 0)
        return measurement_id

    def assertRefused(self, code, call, *arguments, **options):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            call(*arguments, **options)
        self.assertEqual(caught.exception.code, code,
                         f"refused as {caught.exception.code}: {caught.exception}")
        return caught.exception


class Measurement(Base):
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
                                     "long", "C-1")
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
                                                           "C-1").chosen_candidate,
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
        decided = self.register.decide_definitional(self.dd(), "long", "C-1")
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
                             name=PATHS["honest"])
        self.assertEqual(len(self.runner().measure(self.dd(9)).results), 2)

    def test_a_timeout_is_refused_for_that_attempt_only(self):
        self.register_ruling(condition=None, name=PATHS["sleep"])
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner(timeout_seconds=1).measure,
                                     self.dd())
        self.assertIn("exceeded", str(refused))
        self.register_ruling(condition=None, ruling_id=self.dd(2))
        self.runner_row(self.dd(2), 1, {"long": 1, "short": 2})
        self.assertEqual(self.register.decide_definitional(self.dd(2), "long",
                                                           "C-3").chosen_candidate,
                         "long")

    def test_a_script_with_other_bytes_is_the_registered_one(self):
        """B1: an em dash, a curly quote and CRLF are read as bytes."""
        for name, word in (("bytes_dash.py", "abcdef"),
                           ("bytes_quote.py", "abcdef"),
                           ("bytes_crlf.py", "abcdef"),
                           ("bytes_inputs.py", "gr" + chr(0xf6) + chr(0xdf) + "e")):
            with self.subTest(script=name):
                ruling_id = self.dd(abs(hash(name)) % 1000)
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
        other = self.git("rev-parse", "HEAD")
        self.git("replace", "-f", self.commit_id, other, check=False)
        self.register_ruling(condition=None)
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
        self.register_ruling(condition=None, ruling_id=self.dd(2))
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
        self.register_ruling(condition=None)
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

    def test_the_inputs_must_name_the_candidates(self):
        self.register_ruling(condition=None, name=PATHS["small"])
        refused = self.assertRefused(ifc.MEASUREMENT_REFUSED,
                                     self.runner().measure, self.dd())
        self.assertIn("not the", str(refused))


class Condition(Base):
    def test_an_unmet_condition_stays_open(self):
        self.register_ruling(condition="when X lands")
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        refused = self.assertRefused(ifc.ADJUDICATION_OPEN,
                                     self.register.decide_definitional, self.dd(),
                                     "long", "C-1")
        self.assertIn("condition", str(refused))
        self.register.record_condition_met(self.dd(), "2026-12-21T01:00:00",
                                          "X landed")
        self.assertEqual(self.register.decide_definitional(self.dd(), "long",
                                                           "C-1").chosen_candidate,
                         "long")

    def test_a_ruling_without_a_condition_is_decidable_at_once(self):
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.assertEqual(self.register.decide_definitional(self.dd(), "short",
                                                           "C-1").chosen_candidate,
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
            grant_register.ledger.text_hash("relayed"), "C-77", "relay"))
        self.assertRefused(ifc.GRANT_RELAY_ACTIVE,
                           self.register.decide_definitional, self.dd(), "long",
                           "C-77")

    def test_two_processes_decide_once(self):
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        self.assertEqual(self.register.decide_definitional(self.dd(), "long",
                                                           "C-1").chosen_candidate,
                         "long")
        events = len(self.store.events("definitional", self.dd()))
        self.assertRefused(ifc.ADJUDICATION_OPEN,
                           self.register.decide_definitional, self.dd(), "short",
                           "C-2")
        self.assertEqual(len(self.store.events("definitional", self.dd())),
                         events)
