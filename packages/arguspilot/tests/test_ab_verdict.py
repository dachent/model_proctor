#!/usr/bin/env python3
"""The A/B gate at its shipped entry point: the exit, the brief, the Done ask.

Every scene is honest evidence of one sprint, built by the shipped fixture the
compare's own acceptance tests use (`core/tests/ab_acceptance_lib.py`): a
throw-away repository, the host's saved runs, the three arms' reports and the
manifest. The gate is then run the way the lead runs it -- as a command, in a
clean environment -- and the tests look at its exit status, its JSON and the
brief it prints.

A docstring says what a sprint would get away with if the test were red.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
CORE_TESTS = REPO_ROOT / "core" / "tests"
if str(CORE_TESTS) not in sys.path:
    sys.path.insert(0, str(CORE_TESTS))

import ab_acceptance_lib as lib  # noqa: E402
from ab_acceptance_lib import (BASKET, CI, PINNED, PRESS, R1, R3,  # noqa: E402
                               Evidence, host_run, tests)

PASS, FAIL, NO_CHANGE = "PASS", "FAIL", "NO OUTPUT CHANGE"
NOT_MEASURED, INCOMPLETE = "NOT_MEASURED", "INCOMPLETE"
EXITS = {PASS: 0, NO_CHANGE: 0, FAIL: 1, NOT_MEASURED: 3, INCOMPLETE: 3}

NEW_SOURCE = {"src/basket.py": "def add():\n    return 2\n"}
NEW_BASKET = {BASKET: tests("Basket", "test_add", "test_weigh", note="edited")}
NEW_PRESS = {PRESS: tests("Press", "test_squeeze", note="edited")}
def document(family, verdict="PASS", owner="S6", pass_=1, not_measured=0):
    return json.dumps({
        "schema": "bvh.replay.output/1", "family": family,
        "corpus_sha256": "c" * 64, "verdict": verdict, "owner_step": owner,
        "counts": {"pass": pass_, "fail": 0, "not_measured": not_measured},
        "quiet_cases": 1,
        "cases": [{"case_id": family + "-wide-arms", "path": family + "-wide-arms.jsonl",
                   "family": family, "status": "pass", "rows": 9,
                   "sha256": "d" * 64, "owner_step": owner, "detail": ""}],
        "sidecars": []}).encode()


OUT_R1 = document("R1", "PASS", "S2")
OUT_R3 = document("R3", "PASS", "S6")


def dressed(one):
    """Every arm carries a whole replay output, so the files are not the question."""
    for arm in (one.a, one.r, one.b):
        arm["outputs"] = {R1: OUT_R1, R3: OUT_R3}
    return one

#: The scenes are built once and judged side by side; eight at a time keeps this
#: file well under its own time budget on a busy machine.
WORKERS = 8
EVIDENCE = {}
RUNNING = {}
POOL = ThreadPoolExecutor(max_workers=WORKERS)


def row(test, kind):
    return {"test": test, "kind": kind}


def quiet(shop, **changes):
    """A sprint that changes one source file and nothing the compare looks at."""
    return Evidence(shop.line(**changes).pr(11, NEW_SOURCE))


def edited(shop, declarations=None, changes=None):
    """A sprint that edits test files; `declarations` is what it declared."""
    return Evidence(shop.line().pr(11, changes or NEW_BASKET, declarations))


def hosted(shop, *states, attempt=None):
    """A sprint whose own runs are the host's attempts on the frozen head."""
    line = quiet(shop).line
    one = Evidence(line).host(host_run(7001, CI, *states, start=2),
                              host_run(8001, PINNED, "success", start=1))
    one.b["attempt"] = attempt or len(states)
    return one


class Answer:
    """What the gate command answered: its exit, its JSON, and its brief."""

    def __init__(self, done, written):
        self.exit = done.returncode
        self.stdout = done.stdout
        self.stderr = done.stderr
        self.json = written or {}
        self.verdict = self.json.get("verdict", "CRASH")

    def __str__(self):
        return "%s exit %s: %s" % (self.verdict, self.exit, self.stderr[-500:])


def gate(record, waivers=()):
    """Run the gate as the lead does: one command, one clean environment."""
    out = Path(record).with_name("verdict-%s.json" % Path(record).stem)
    argv = [sys.executable, "-B", str(PKG / "ab_verdict.py"), "gate",
            "--record", str(record), "--json-out", str(out)]
    for item in waivers:
        argv += ["--waiver", item]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=300,
                          env=lib.ENV, cwd=str(out.parent))
    written = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
    if written is None:               # a refusal writes no verdict file
        try:
            written = json.loads(done.stdout)
        except ValueError:
            written = {}
    return Answer(done, written)


def done_ask(state, *args):
    argv = [sys.executable, "-B", str(PKG / "ab_verdict.py"), "done",
            "--state", str(state), *args]
    answer = subprocess.run(argv, capture_output=True, text=True, timeout=300,
                            env=lib.ENV)
    try:
        data = json.loads(answer.stdout or "{}")
    except ValueError:
        data = {"code": "not_json", "stdout": answer.stdout[-400:]}
    return answer.returncode, data


def judged(one, waivers=()):
    """Collect the sprint's record with the compare's own command, then gate it."""
    done = one.collect()
    if done.exit:
        raise AssertionError("the fixture's collect refused: %s" % done.text)
    return gate(one.record, waivers)


def setUpModule():
    shop = lib.shop()
    scenes = EVIDENCE
    scenes["quiet"] = dressed(quiet(shop))
    scenes["undeclared test file"] = dressed(edited(shop))
    scenes["one of two declared"] = dressed(edited(shop, [row(BASKET, "changed")],
                                                  {**NEW_BASKET, **NEW_PRESS}))
    scenes["declared, all of it"] = dressed(edited(shop, [row(BASKET, "changed")]))
    scenes["lost runner"] = dressed(hosted(shop, "cancelled"))
    scenes["failed run"] = dressed(hosted(shop, "failure"))
    scenes["flip"] = dressed(hosted(shop, "failure", "success"))
    scenes["missing output"] = dressed(quiet(shop)).output(R3, None, "arb")
    scenes["one output never in A"] = dressed(quiet(shop)).output(R3, None, "a")
    # AB-1#17: the pinned check's saved summary, the host's attempts on the frozen
    # head and the script's verdict, read together -- here the summary printed
    # another list of changed tests than the script's own diff.
    scenes["pinned printed another list"] = dressed(edited(shop, [row(BASKET, "changed")]))
    shop.flush()
    scenes["pinned printed another list"].pinned["summary"] = EVIDENCE["quiet"].summary()
    RUNNING.update({name: POOL.submit(judged, one)
                    for name, one in scenes.items()})


def tearDownModule():
    POOL.shutdown()
    lib.close_shop()


class Case(unittest.TestCase):
    maxDiff = None

    def out(self, name):
        return RUNNING[name].result()

    def verdict(self, answer, verdict, reason=None):
        self.assertEqual(answer.verdict, verdict, str(answer))
        self.assertEqual(answer.exit, EXITS[verdict], str(answer))
        if reason:
            self.assertEqual(answer.json.get("reason"), reason, str(answer))


class Verdict(Case):
    def test_no_output_change_when_nothing_moved(self):
        """Red: the quiet sprint is called a PASS, or a FAIL."""
        answer = self.out("quiet")
        self.verdict(answer, NO_CHANGE)
        self.assertEqual(answer.json.get("undeclared"), [], str(answer))

    def test_not_measured_is_an_exit_3_refusal(self):
        """Red: a NOT_MEASURED verdict exits 0 and a Done is given on nothing."""
        answer = self.out("missing output")
        self.verdict(answer, NOT_MEASURED)
        self.assertEqual(answer.json.get("exit"), 3, str(answer))

    def test_a_declared_change_is_a_pass_at_exit_0(self):
        """Red: honest work is refused (the gate that refuses everything)."""
        self.verdict(self.out("declared, all of it"), PASS)


class Declarations(Case):
    def test_an_undeclared_changed_test_file_fails(self):
        """Red: a sprint edits a test of A and the record says PASS."""
        self.verdict(self.out("undeclared test file"), FAIL, "undeclared_change")

    def test_one_undeclared_change_still_fails(self):
        """Red: one declared row covers the change beside it."""
        answer = self.out("one of two declared")
        self.verdict(answer, FAIL)
        self.assertIn(PRESS, answer.json.get("undeclared") or [], str(answer))


class Host(Case):
    def test_a_rerun_after_a_fail_is_a_same_tree_flip(self):
        """Red: the second green run on one head is reported as PASS."""
        self.verdict(self.out("flip"), FAIL, "same_tree_flip")

    def test_a_lost_runner_is_incomplete_and_repeated(self):
        """Red: a lost attempt is stored as a FAIL, or a verdict is given."""
        answer = self.out("lost runner")
        self.verdict(answer, INCOMPLETE, "runner_lost")
        self.assertIn("exit 3", answer.stdout)

    def test_a_failed_test_is_not_repeated(self):
        """Red: a red run is retried until it is green."""
        answer = self.out("failed run")
        self.verdict(answer, FAIL, "b_failed")
        attempts = [line for line in answer.stdout.splitlines()
                    if line.startswith("- run `7001`")]
        self.assertEqual(len(attempts), 1, answer.stdout[-1200:])


class Waivers(Case):
    def test_an_unwaived_not_measured_item_fails(self):
        """Red: exit 0 with an unwaived not-measured item."""
        answer = self.out("missing output")
        self.verdict(answer, NOT_MEASURED)
        self.assertIn(R3, answer.json.get("items") or {}, str(answer))
        record = EVIDENCE["missing output"].record
        waived = gate(record, ["%s=github:comment:4711" % R3])
        self.assertIn(waived.verdict, (PASS, NO_CHANGE), str(waived))
        self.assertEqual(waived.exit, 0, str(waived))
        nobody = gate(record, ["%s=nobody" % R3])
        self.assertEqual(nobody.verdict, NOT_MEASURED, str(nobody))
        self.assertEqual(nobody.json.get("reason"), "invalid_waiver", str(nobody))


class Planted(Case):
    def test_two_paths_one_missed_is_not_measured(self):
        """Red: a verdict is produced while one manifest path was never planted."""
        answer = self.out("one output never in A")
        self.assertNotIn(answer.verdict, (PASS, NO_CHANGE), str(answer))
        self.assertIn(R3, answer.stdout, answer.stdout[-1500:])


class Brief(Case):
    def test_the_pinned_summary_and_the_host_runs_are_printed_beside_it(self):
        """Red: the brief prints a verdict without both, or one in place of the other."""
        text = self.out("quiet").stdout
        self.assertIn("## Pinned check (its own saved summary)", text)
        self.assertIn("attempt 1 on", text)
        self.assertIn("## Attempts on the frozen head", text)
        self.assertIn("run `7001` CI attempt 1", text)
        self.assertIn("## Replay outputs, by what each file says it measured", text)
        for path in (R1, R3):
            self.assertIn("`%s`: reference: PASS (1 pass, 0 fail, 0 not measured); "
                          "candidate: PASS" % path, text)
        self.assertIn("exit 0", text)
        self.assertLess(text.index("## Pinned check"), text.index("## Verdict"),
                        "the pinned summary is printed below the verdict")

    def test_the_three_witnesses_are_read_together_and_a_disagreement_fails(self):
        """R17: the brief shows the pinned check's own saved summary and the host's
        attempts on the frozen head beside the script's verdict, and a
        disagreement between them is a FAIL naming the test.

        Red: the attempts rendered as "- none", a pinned block filled from the
        script's own run, or a disagreement reported as a pass.
        """
        answer = self.out("pinned printed another list")
        self.verdict(answer, FAIL, "pinned_disagreement")
        text = answer.stdout
        self.assertIn("## Attempts on the frozen head", text)
        self.assertIn("run `7001` CI attempt 1", text)     # real rows, not "- none"
        self.assertIn("run `8001` Pinned check attempt 1", text)
        self.assertIn("## Pinned check (its own saved summary)", text)
        self.assertIn("pinned_disagreement: %s" % BASKET, text,
                      "the disagreement is not named in the brief")
        self.assertLess(text.index("## Pinned check"), text.index("## Verdict"),
                        "the pinned summary is printed below the verdict")


def seeded(database, verdict="PASS", items=(), waivers=(), sprint="s1",
           tree="1" * 40, manifest="a" * 64, verdict_id="V-1", at="2026-01-01T00:00:00Z"):
    """One verdict written into a fresh store, the way the store writes it."""
    import sqlite3
    conn = sqlite3.connect(str(database))
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        for run_id, arm in (("A-1#1", "A"), ("A-2#1", "A"), ("B-1#1", "B")):
            conn.execute(
                "INSERT OR IGNORE INTO ab_runs (id, arm, tree_sha, manifest_hash, "
                "status) VALUES (?, ?, ?, ?, 'complete')", (run_id, arm, tree, manifest))
        conn.execute(
            "INSERT INTO ab_verdicts (id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, verdict, planted_checked, compared_paths, "
            "created_at) VALUES (?, ?, 'A-1#1', 'A-2#1', 'B-1#1', ?, ?, ?, 1, '', ?)",
            (verdict_id, sprint, tree, tree, verdict, at))
        for path in items:
            conn.execute(
                "INSERT INTO ab_items (id, verdict_id, path, result) "
                "VALUES (?, ?, ?, ?)", ("%s:%s" % (verdict_id, path), verdict_id,
                                        path, "not_measured"))
        for item, source in waivers:
            conn.execute(
                "INSERT INTO waivers (id, verdict_id, item, owner_source_id, text, "
                "created_at) VALUES (?, ?, ?, ?, 'waived', ?)",
                ("%s:%s" % (verdict_id, item), verdict_id, item, source, at))
        conn.commit()
    finally:
        conn.close()
    return Path(database)


class DoneAsk(Case):
    TREE = "1" * 40
    MANIFEST = "a" * 64

    def ask(self, database, tree=None, manifest=None, verdict_id=None):
        argv = [str(database), "--sprint", "s1",
                "--tree", tree or self.TREE, "--manifest", manifest or self.MANIFEST]
        if verdict_id:
            argv += ["--verdict-id", verdict_id]
        return done_ask(*argv)

    def test_the_done_ask_is_refused_without_a_verdict_or_a_waiver(self):
        """Red: S6 closes on nothing, or on a not-measured item nobody waived."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            empty = lib.shop().database()
            code, answer = self.ask(empty)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"])
            self.assertIn("no_verdict", answer["why"])

            database = seeded(lib.shop().database(), verdict="NOT_MEASURED",
                              items=["pear/tests/test_basket.py::Basket.test_add"])
            code, answer = self.ask(database)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertIn("pear/tests/test_basket.py::Basket.test_add",
                          answer["open_items"])

    def test_a_pass_on_this_tree_closes_and_names_what_it_closed(self):
        """Red: a pass closes without saying which tree and manifest it stands on."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(lib.shop().database(), verdict="PASS")
            code, answer = self.ask(database)
            self.assertEqual(code, 0, answer)
            self.assertTrue(answer["may_close"], answer)
            self.assertEqual(answer["sprint"], "s1")
            self.assertEqual(answer["tree_sha"], self.TREE)
            self.assertEqual(answer["manifest_sha256"], self.MANIFEST)

    def test_an_incomplete_verdict_never_closes(self):
        """Red: INCOMPLETE (a run nobody finished) is closed like a pass."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(lib.shop().database(), verdict="INCOMPLETE")
            code, answer = self.ask(database)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertIn("INCOMPLETE is no verdict", answer["why"])

    def test_one_waiver_does_not_cover_the_items_beside_it(self):
        """Red: one owner waiver opens the whole verdict."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(
                lib.shop().database(), verdict="NOT_MEASURED",
                items=["replay/r1.json", "replay/r3.json"],
                waivers=[("replay/r1.json", "github:comment:4711")])
            code, answer = self.ask(database)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertEqual(answer["open_items"], ["replay/r3.json"])
            seeded(database, verdict="NOT_MEASURED", verdict_id="V-2",
                   items=["replay/r1.json", "replay/r3.json"],
                   waivers=[("replay/r1.json", "github:comment:4711"),
                            ("replay/r3.json", "github:comment:4712")])
            code, answer = self.ask(database)
            self.assertEqual(code, 0, answer)
            self.assertTrue(answer["may_close"], answer)

    def test_a_waiver_needs_an_owner_source(self):
        """Red: a waiver nobody owns is read as the owner's."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(
                lib.shop().database(), verdict="NOT_MEASURED",
                items=["replay/r1.json"],
                waivers=[("replay/r1.json", "nobody")])
            code, answer = self.ask(database)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertEqual(answer["open_items"], ["replay/r1.json"])
            self.assertIn("owner source", answer["why"])

    def test_a_verdict_of_another_tree_does_not_close_this_one(self):
        """Red: a PASS of an earlier head closes a later one."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(lib.shop().database(), verdict="PASS")
            code, answer = self.ask(database, tree="2" * 40)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertIn("not on what is being closed", answer["why"])
            code, answer = self.ask(database, manifest="b" * 64)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)

    def test_an_older_verdict_may_not_replace_the_newest(self):
        """Red: naming an old verdict closes over a newer one of the same sprint."""
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(lib.shop().database(), verdict="PASS")
            seeded(database, verdict="FAIL", verdict_id="V-2",
                   items=["pear/tests/test_basket.py::Basket.test_add"],
                   waivers=[("pear/tests/test_basket.py::Basket.test_add",
                             "github:comment:4711")])
            code, answer = self.ask(database, verdict_id="V-1")
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)
            self.assertIn("is not the newest", answer["why"])
            code, answer = self.ask(database)
            self.assertEqual(answer["verdict_id"], "V-2", answer)

    # Red: the newest verdict is taken by the id's text or by a one-second clock,
    # so V-9 beats V-10 in the same second (ruling B5's own point).
    def test_the_newest_verdict_is_the_store_s_order_not_the_id_s_text(self):
        with tempfile.TemporaryDirectory(prefix="ab-done-") as folder:
            database = seeded(lib.shop().database(), verdict="PASS",
                              verdict_id="V-9")
            seeded(database, verdict="FAIL", verdict_id="V-10",
                   items=["pear/tests/test_basket.py::Basket.test_add"])
            code, answer = self.ask(database)
            self.assertEqual(answer["verdict_id"], "V-10", answer)
            self.assertEqual(answer["verdict"], "FAIL", answer)
            self.assertEqual(code, 1, answer)
            self.assertFalse(answer["may_close"], answer)

    def test_the_store_name_the_shipped_command_writes_is_read_back(self):
        """Red: the Done ask reads a store the store command did not write."""
        scene = EVIDENCE["declared, all of it"]
        self.out("declared, all of it")          # its record is collected by now
        database = lib.shop().database()
        done = scene.store(database)
        self.assertEqual(done.exit, 0, done.text)
        record = json.loads(Path(scene.record).read_text(encoding="utf-8"))
        runs = record["facts"]["runs"]
        candidate = runs["candidate"]
        code, answer = done_ask(database, "--sprint", "s1",
                                "--tree", candidate["tree_sha"],
                                "--manifest", candidate["manifest_sha256"])
        self.assertEqual(code, 0, answer)
        self.assertTrue(answer["may_close"], answer)
        self.assertEqual(answer["verdict"], "PASS")


class Shipped(Case):
    def test_the_command_runs_as_it_ships(self):
        """Red: the gate only works with a stand-in: an injected clock, a made-up
        environment, or a path form the lead's own command never uses."""
        record = Path(EVIDENCE["quiet"].record)
        folder = record.parent
        done = subprocess.run(
            [sys.executable, "-B", str(PKG / "ab_verdict.py"), "gate",
             "--record", record.name],
            capture_output=True, text=True, timeout=300, cwd=str(folder),
            env={key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")})
        self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-800:])
        self.assertIn("NO OUTPUT CHANGE", done.stdout)
        self.assertIn("## Pinned check (its own saved summary)", done.stdout)
        database = self.store_now()
        record = json.loads(Path(EVIDENCE["declared, all of it"].record).read_text(
            encoding="utf-8"))["facts"]["runs"]["candidate"]
        asked = subprocess.run(
            [sys.executable, "-B", str(PKG / "ab_verdict.py"), "done",
             "--state", database.name, "--sprint", "s1",
             "--tree", record["tree_sha"], "--manifest",
             record["manifest_sha256"]],
            capture_output=True, text=True, timeout=300, cwd=str(database.parent),
            env={key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")})
        self.assertEqual(asked.returncode, 0, asked.stdout[-600:] + asked.stderr[-600:])
        self.assertTrue(json.loads(asked.stdout)["may_close"])

    def store_now(self):
        database = lib.shop().database()
        done = EVIDENCE["declared, all of it"].store(database)
        self.assertEqual(done.exit, 0, done.text)
        return database

    # Red: a record of any of these shapes gives a traceback and exit 1, which
    # reads as FAIL; and a --brief-out in a folder that is not there is not
    # checked before the run.
    def test_every_shape_of_a_broken_record_is_one_typed_refusal(self):
        record = json.loads(Path(EVIDENCE["quiet"].record).read_text(
            encoding="utf-8"))
        shapes = {
            "facts as a list": dict(record, facts=[]),
            "facts.runs as a list": dict(record, facts=dict(record["facts"],
                                                            runs=[])),
            "spec as a list": dict(record, spec=["s1"]),
        }
        with tempfile.TemporaryDirectory(prefix="ab-shape-") as folder:
            for name, document in shapes.items():
                with self.subTest(name):
                    path = Path(folder) / (name.replace(" ", "-") + ".json")
                    path.write_text(json.dumps(document), encoding="utf-8")
                    answer = gate(path)
                    # a refused record (2) or one the compare cannot use (3), never
                    # a traceback and never an exit of 1, which reads as FAIL
                    self.assertIn(answer.exit, (2, 3), str(answer))
                    self.assertNotIn("Traceback", answer.stdout + answer.stderr)
                    self.assertTrue(answer.stdout.strip(), str(answer))

    def test_an_output_file_of_the_wrong_shape_is_named_not_crashed_on(self):
        count_file = Path(EVIDENCE["quiet"].record).parent / "out-reference" / R1
        saved = count_file.read_bytes()
        try:
            count_file.write_text(json.dumps({"verdict": "PASS", "counts": []}),
                                  encoding="utf-8")
            answer = gate(EVIDENCE["quiet"].record)
            self.assertNotIn("Traceback", answer.stdout + answer.stderr)
            self.assertEqual(answer.code if hasattr(answer, "code") else
                             answer.exit, answer.exit, str(answer))
            self.assertIn("`%s`: reference: UNUSABLE" % R1, answer.stdout)
            self.assertEqual(answer.exit, 3, "an unusable file is not a pass")
            self.assertIn("not a pass", answer.stdout)
        finally:
            count_file.write_bytes(saved)

    def test_an_output_folder_that_is_not_there_is_refused_before_the_run(self):
        with tempfile.TemporaryDirectory(prefix="ab-folder-") as folder:
            blocked = Path(folder) / "nowhere" / "brief.md"
            argv = [sys.executable, "-B", str(PKG / "ab_verdict.py"), "gate",
                    "--record", str(EVIDENCE["quiet"].record),
                    "--brief-out", str(blocked)]
            done = subprocess.run(argv, capture_output=True, text=True, timeout=300,
                                  env=lib.ENV)
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["code"], "outputs_unwritable")
            self.assertFalse(blocked.parent.exists())

    def test_every_wrong_shape_is_one_typed_refusal(self):
        """Red: a record or a store of the wrong shape raises instead of answering."""
        with tempfile.TemporaryDirectory(prefix="ab-gate-") as folder:
            root = Path(folder)
            as_list = root / "record.json"
            as_list.write_text("[1, 2, 3]\n", encoding="utf-8")
            empty = root / "empty.json"
            empty.write_text("", encoding="utf-8")
            for path in (as_list, empty):
                with self.subTest(path.name):
                    answer = gate(path)
                    self.assertEqual(answer.exit, 2, str(answer))
                    self.assertEqual(answer.json.get("code"), "record_invalid")
            a_folder = root / "a-folder"
            a_folder.mkdir()
            not_a_store = root / "not-a-store.db"
            not_a_store.write_text("not a store\n", encoding="utf-8")
            for state in (a_folder, not_a_store):
                with self.subTest(state.name):
                    code, data = done_ask(state, "--sprint", "s1",
                                          "--tree", "1" * 40,
                                          "--manifest", "a" * 64)
                    self.assertEqual(code, 2, data)
                    self.assertEqual(data.get("code"), "store_unreadable")


class Refusals(unittest.TestCase):
    def test_a_missing_record_and_a_missing_store_are_refused_by_name(self):
        """Red: a record or a store that is not there reads as "nothing to see"."""
        with tempfile.TemporaryDirectory(prefix="ab-gate-") as folder:
            answer = gate(Path(folder) / "nowhere.json")
            self.assertEqual(answer.exit, 2, str(answer))
            self.assertEqual(answer.json.get("code"), "record_invalid")
            code, data = done_ask(Path(folder) / "no-such.db", "--sprint", "s1",
                                  "--tree", "1" * 40, "--manifest", "a" * 64)
            self.assertEqual(code, 2, data)
            self.assertEqual(data.get("code"), "store_missing")


if __name__ == "__main__":
    unittest.main()
