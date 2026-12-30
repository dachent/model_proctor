"""The count contract and the registration check (PUB-1a; plan 4.3 R11, table 5 #22).

A count script is registered only after it counts the control corpus the way the
corpus says it should; a count that names no script is refused; a project's own
count is checked against that script's run on the project's own rows.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
if str(PKG) not in sys.path:
    sys.path.insert(0, str(PKG))
CORPUS = HERE / "fixtures" / "count-corpus"
COUNTS = PKG / "counts.py"
GOOD = CORPUS / "count_rows.py"
#: The harness's own count script (`scripts/count_rows.py`), the shipped one.
SHIPPED_SCRIPT = HERE.parents[2] / "scripts" / "count_rows.py"
WRONG = (CORPUS / "wrong_duplicate.py", CORPUS / "wrong_contrary.py",
         CORPUS / "wrong_sum.py", CORPUS / "wrong_category.py")


def run_counts(*args, cwd=None):
    with tempfile.TemporaryDirectory(prefix="counts-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(COUNTS), *args],
                              cwd=cwd or scratch, env=env, capture_output=True,
                              text=True, timeout=600)


def report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Base(unittest.TestCase):
    def folder(self):
        return Path(tempfile.mkdtemp(prefix="counts-out-"))


def corpus_copy(destination, rows, expected=None):
    """A corpus folder; `expected` defaults to the answer a careful reader gives."""
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "rows.jsonl").write_text(rows, encoding="utf-8", newline="\n")
    (destination / "classes.txt").write_text("unit\n", encoding="utf-8", newline="\n")
    answer = expected or {"schema": "bvh.counts.expected/1", "classes": ["unit"],
                          "rows": 1, "per_class": {"unit": 1}, "total": 1,
                          "duplicate": 0, "contrary": 0, "unclassifiable": 0}
    (destination / "expected.json").write_text(json.dumps(answer), encoding="utf-8")
    return destination


class Registration(Base):
    def test_a_script_that_mis_totals_the_corpus_is_not_registered(self):
        # #8 (+R11): the duplicate counted twice, the contrary row dropped, the
        # rows not adding up, and a duplicate booked as contrary.
        out = self.folder()
        for script in WRONG:
            with self.subTest(script=script.name):
                register = out / (script.stem + ".json")
                got = run_counts("--corpus", str(CORPUS), "--script", str(script),
                                 "--register", str(register))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                answer = report(got)
                self.assertEqual(answer["code"], "count_mis_total")
                self.assertFalse(answer["registered"])
                self.assertFalse(register.exists(),
                                 "a mis-totalling script was registered")
        good = out / "good.json"
        got = run_counts("--corpus", str(CORPUS), "--script", str(GOOD),
                         "--register", str(good))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        row = json.loads(good.read_text(encoding="utf-8"))
        self.assertEqual(row["schema"], "bvh.counts.registration/1")
        self.assertEqual(row["per_class"], {"integration": 1, "unit": 3})

    def test_a_count_without_a_script_is_rejected(self):
        # #9: a typed total that no script measured is a number, not a count.
        out = self.folder()
        record = out / "count.json"
        record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                      "rows": str(out / "rows.jsonl"),
                                      "total": 3,
                                      "per_class": {"unit": 2, "integration": 1}}),
                          encoding="utf-8")
        register = out / "registered.json"
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(register))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_record_invalid")
        self.assertFalse(register.exists())

    def test_a_count_that_counted_nothing_of_the_project_is_refused(self):
        # ruling 10: a record with no rows is the corpus's own answer, not a count.
        out = self.folder()
        record = out / "count.json"
        record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                      "script": {"path": str(GOOD)},
                                      "total": 3,
                                      "per_class": {"unit": 2, "integration": 1}}),
                          encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_record_invalid")
        self.assertFalse(answer["registered"])

    def test_a_projects_own_count_is_checked_against_its_script(self):
        # B6: the corpus proves the script; the project's rows are what is counted.
        out = self.folder()
        rows = out / "project.jsonl"
        rows.write_text(
            '{"id": "p1", "class": "unit", "result": "pass"}\n'
            '{"id": "p2", "class": "unit", "result": "pass"}\n'
            '{"id": "p3", "class": "integration", "result": "fail"}\n'
            '{"id": "p1", "class": "unit", "result": "pass"}\n', encoding="utf-8")
        record = out / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1",
            "script": {"path": str(GOOD)},
            "rows": str(rows),
            "classes": ["unit", "integration"],
            "total": 3, "per_class": {"unit": 2, "integration": 1}}),
            encoding="utf-8")
        registered = out / "registered.json"
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(registered))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        row = json.loads(registered.read_text(encoding="utf-8"))
        self.assertEqual(row["total"], 3, "the project's own total, not the corpus's")
        self.assertEqual(row["rows"], 4)
        self.assertEqual(row["duplicate"], 1)
        self.assertEqual(row["counted"]["rows"], str(rows))


class Contract(Base):
    def test_the_corpus_must_hold_a_duplicate_a_contrary_and_an_unclassifiable_row(self):
        # ruling 5: the rows carry their own marks, and the tool counts them.
        thin = corpus_copy(self.folder() / "thin",
                           '{"id": "c1", "class": "unit", "result": "pass"}\n',
                           {"schema": "bvh.counts.expected/1", "classes": ["unit"],
                            "rows": 1, "per_class": {}, "total": 0,
                            "duplicate": 1, "contrary": 1, "unclassifiable": 1})
        got = run_counts("--corpus", str(thin), "--script", str(GOOD),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_corpus_unfit")
        self.assertFalse(answer["registered"])
        # a corpus whose own answer disagrees with its marks is refused too
        lied = corpus_copy(self.folder() / "lied",
                           '{"id": "c1", "class": "unit", "result": "pass"}\n'
                           '{"id": "c1", "class": "unit", "result": "pass",'
                           ' "mark": "duplicate"}\n',
                           {"schema": "bvh.counts.expected/1", "classes": ["unit"],
                            "rows": 2, "per_class": {"unit": 1}, "total": 1,
                            "duplicate": 0, "contrary": 0, "unclassifiable": 1})
        got = run_counts("--corpus", str(lied), "--script", str(GOOD))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_corpus_unfit")

    def test_the_corpus_document_of_the_wrong_type_is_a_typed_refusal(self):
        # ruling 5: wrong types and undecodable files are refusals, not tracebacks.
        base = {"schema": "bvh.counts.expected/1", "classes": ["unit"], "rows": 1,
                "per_class": {"unit": 1}, "total": 1, "duplicate": 1,
                "contrary": 1, "unclassifiable": 0}
        for change in ({"rows": "x"}, {"total": "1"}, {"classes": 5},
                       {"per_class": []}, {"duplicate": None}):
            with self.subTest(change=change):
                document = dict(base)
                document.update(change)
                folder = corpus_copy(self.folder() / "odd",
                                     '{"id": "c1", "class": "unit",'
                                     ' "result": "pass", "mark": "duplicate"}\n'
                                     '{"id": "c2", "class": "unit",'
                                     ' "result": "pass", "mark": "contrary"}\n',
                                     document)
                got = run_counts("--corpus", str(folder), "--script", str(GOOD))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                self.assertEqual(report(got)["code"], "count_corpus_unfit")
        broken = self.folder() / "undecodable"
        corpus_copy(broken, '{"id": "c1", "class": "unit", "result": "pass"}\n')
        (broken / "classes.txt").write_bytes(b"\xff\xfe\x00bad")
        got = run_counts("--corpus", str(broken), "--script", str(GOOD))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_corpus_unfit")

    def test_the_control_corpus_itself_adds_up(self):
        expected = json.loads((CORPUS / "expected.json").read_text(encoding="utf-8"))
        for shape in ("duplicate", "contrary", "unclassifiable"):
            self.assertGreaterEqual(expected[shape], 1, shape)
        accounted = (expected["duplicate"] + expected["contrary"]
                     + expected["unclassifiable"] + expected["total"])
        self.assertEqual(accounted, expected["rows"])
        self.assertEqual(expected["classes"],
                         (CORPUS / "classes.txt").read_text(encoding="utf-8").split())

    def test_a_relative_corpus_path_is_resolved_before_the_child_runs(self):
        # B7: the child runs in its own cwd; a relative path must still work.
        relative = os.path.relpath(str(CORPUS), str(PKG))
        got = run_counts("--corpus", relative, "--script", str(GOOD),
                         cwd=str(PKG))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(report(got)["registered"])

    def test_a_script_answering_nonsense_is_a_typed_refusal(self):
        # B8: an answer that is not a count is refused by name, not a crash.
        out = self.folder()
        for body in ('{"rows": 8, "per_class": {"unit": "two"}, "duplicate": 2,'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}',
                     '{"rows": 8, "per_class": [], "duplicate": 2,'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}',
                     '{"rows": 8, "per_class": {}, "duplicate": "two",'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}'):
            with self.subTest(body=body[:40]):
                script = out / "odd.py"
                script.write_text(
                    "import sys\nprint(%r)\n" % body, encoding="utf-8")
                got = run_counts("--corpus", str(CORPUS), "--script", str(script),
                                 "--register", str(out / "row.json"))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                self.assertEqual(report(got)["code"], "count_script_failed")

    def test_a_record_whose_total_disagrees_with_its_script_is_refused(self):
        out = self.folder()
        rows = out / "project.jsonl"
        rows.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n',
                        encoding="utf-8")
        record = out / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "total": 6,
            "per_class": {"unit": 3, "integration": 3},
            "rows": str(rows), "classes": ["unit", "integration"],
            "script": {"path": str(GOOD)}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(out / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("total", answer["detail"])

    def test_a_record_with_a_total_and_no_split_is_refused(self):
        out = self.folder()
        rows = out / "project.jsonl"
        rows.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n',
                        encoding="utf-8")
        record = out / "count.json"
        record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                      "total": 1, "rows": str(rows),
                                      "script": {"path": str(GOOD)}}),
                          encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(out / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("per_class", answer["detail"])

    def test_the_candidate_cannot_reach_the_answer(self):
        # ruling 4: the child gets a copy of the rows in its own folder.
        out = self.folder()
        peeker = out / "peeker.py"
        peeker.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "folder = Path(sys.argv[1]).resolve().parent\n"
            "for name in ('expected.json', 'classes.json'):\n"
            "    if (folder / name).exists():\n"
            "        print((folder / name).read_text())\n"
            "        raise SystemExit(0)\n"
            "print('no answer here')\n",
            encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--script", str(peeker))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_script_failed")
        # and a script that prints constants is not the corpus's answer: it
        # cannot answer the derived corpus, whose answer no constant holds
        constant = out / "constant.py"
        constant.write_text(
            "import json\nprint(json.dumps({'rows': 8, 'per_class': {'unit': 2,"
            " 'integration': 1}, 'duplicate': 2, 'contrary': 1,"
            " 'unclassifiable': 2, 'total': 3}))\n", encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--script", str(constant))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_mis_total")

    def test_a_script_that_does_not_answer_is_not_registered(self):
        with tempfile.TemporaryDirectory(prefix="counts-run-") as scratch:
            raised = Path(scratch, "raised.py")
            raised.write_text("raise SystemExit('no answer at all')\n",
                              encoding="utf-8")
            right = Path(scratch, "right_but_failed.py")
            right.write_text(
                "import json, os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import count_rows\n"
                "classes = [line.strip() for line in open(sys.argv[2],"
                " encoding='utf-8') if line.strip()]\n"
                "print(json.dumps(count_rows.tally(sys.argv[1], classes),"
                " sort_keys=True))\n"
                "sys.exit(3)\n" % str(CORPUS), encoding="utf-8")
            out = self.folder()
            for script in (raised, right):
                with self.subTest(script=script.name):
                    register = out / (script.stem + ".json")
                    got = run_counts("--corpus", str(CORPUS), "--script",
                                     str(script), "--register", str(register))
                    self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                    self.assertEqual(report(got)["code"], "count_script_failed")
                    self.assertFalse(register.exists())


class CorpusMustBeFit(Base):
    """17/18: a corpus with no awkward row proves nothing, so it is refused.

    The control's own note: "a corpus with no awkward row cannot tell a
    miscounting script from a counting one, so it is refused; one with all three
    is not". The marks are the corpus's own labels, and the copy the script reads
    carries none of them.
    """

    def corpus(self, name, rows, answer):
        return corpus_copy(self.folder() / name, rows, dict(
            {"schema": "bvh.counts.expected/1", "classes": ["unit"]}, **answer))

    def test_a_corpus_of_plain_rows_is_refused(self):
        thin = self.corpus("thin",
                           '{"id": "c1", "class": "unit", "result": "pass"}\n'
                           '{"id": "c2", "class": "unit", "result": "pass"}\n',
                           {"rows": 2, "per_class": {"unit": 2}, "total": 2,
                            "duplicate": 0, "contrary": 0, "unclassifiable": 0})
        got = run_counts("--corpus", str(thin), "--script", str(GOOD),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_corpus_unfit")

    def test_a_corpus_missing_one_awkward_shape_is_refused(self):
        # a duplicate and an unclassifiable row, no contrary: still unfit
        partial = self.corpus(
            "partial",
            '{"id": "c1", "class": "unit", "result": "pass"}\n'
            '{"id": "c1", "class": "unit", "result": "pass", "mark": "duplicate"}\n'
            '{"note": "not a row", "mark": "unclassifiable"}\n',
            {"rows": 3, "per_class": {"unit": 1}, "total": 1,
             "duplicate": 1, "contrary": 0, "unclassifiable": 1})
        got = run_counts("--corpus", str(partial), "--script", str(GOOD))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_corpus_unfit")

    def test_the_copy_the_script_reads_carries_no_mark(self):
        # 19b: a script that takes the corpus's own labels as its work list
        # is right while they are there, and has nothing to read once stripped
        cheat = self.folder() / "marks.py"
        cheat.write_text(
            "import json, sys\n"
            "classes = [one.strip() for one in open(sys.argv[2],"
            " encoding='utf-8') if one.strip()]\n"
            "rows = duplicate = contrary = unclassifiable = 0\n"
            "per_class = {}\n"
            "for line in open(sys.argv[1], encoding='utf-8'):\n"
            "    if not line.strip():\n"
            "        continue\n"
            "    rows += 1\n"
            "    try:\n"
            "        row = json.loads(line)\n"
            "    except ValueError:\n"
            "        unclassifiable += 1\n"
            "        continue\n"
            "    if not isinstance(row, dict):\n"
            "        unclassifiable += 1\n"
            "        continue\n"
            "    mark = row.get('mark')\n"
            "    if mark == 'duplicate':\n"
            "        duplicate += 1\n"
            "    elif mark == 'contrary':\n"
            "        contrary += 1\n"
            "    elif mark == 'unclassifiable':\n"
            "        unclassifiable += 1\n"
            "    elif row.get('class') in classes:\n"
            "        per_class[row['class']] = per_class.get(row['class'], 0) + 1\n"
            "    else:\n"
            "        unclassifiable += 1\n"
            "print(json.dumps({'rows': rows, 'per_class': per_class,\n"
            "                  'duplicate': duplicate, 'contrary': contrary,\n"
            "                  'unclassifiable': unclassifiable,\n"
            "                  'total': sum(per_class.values())}))\n",
            encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--script", str(cheat),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_mis_total")

    def test_a_script_that_answers_the_corpus_but_not_a_derived_one_is_refused(self):
        # 19a: the same rows with every second one left out, and our own answer
        spreadsheet = self.folder() / "spreadsheet.py"
        currency = {"rows": 10, "per_class": {"unit": 3, "integration": 1},
                    "duplicate": 2, "contrary": 1, "unclassifiable": 3,
                    "total": 4}
        spreadsheet.write_text(
            "import json, sys\n"
            "rows = sum(1 for line in open(sys.argv[1], encoding='utf-8')"
            " if line.strip())\n"
            "print(json.dumps(%r if rows == 10 else"
            " {'rows': rows, 'per_class': {}, 'duplicate': rows,"
            " 'contrary': 0, 'unclassifiable': 0, 'total': 0}))\n"
            % (currency,), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--script", str(spreadsheet),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("derived", answer["detail"])
        # the real script is right on both, and is registered
        register = self.folder() / "good.json"
        got = run_counts("--corpus", str(CORPUS), "--script", str(GOOD),
                         "--register", str(register))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(register.exists())

    def test_the_project_answer_must_count_the_files_own_rows(self):
        # 20: a dual-mode stub fabricates 999 on a one-row project file
        out = self.folder()
        stub = out / "stub.py"
        stub.write_text(
            "import json, sys\n"
            "lines = [one for one in open(sys.argv[1], encoding='utf-8')"
            " if one.strip()]\n"
            "if any(('\"c' + str(one) + '\"') in ''.join(lines)"
            " for one in range(9)):\n"
            "    sys.path.insert(0, '@CORPUS@')\n"
            "    import count_rows\n"
            "    classes = [one.strip() for one in open(sys.argv[2],"
            " encoding='utf-8') if one.strip()]\n"
            "    print(json.dumps(count_rows.tally(sys.argv[1], classes),"
            " sort_keys=True))\n"
            "else:\n"
            "    print(json.dumps({'rows': 999, 'per_class': {'unit': 999},"
            " 'duplicate': 0, 'contrary': 0, 'unclassifiable': 0,"
            " 'total': 999}))\n".replace("@CORPUS@", CORPUS.as_posix()),
            encoding="utf-8")
        rows = out / "project.jsonl"
        rows.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n',
                        encoding="utf-8")
        record = out / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(stub)},
            "rows": str(rows), "classes": ["unit"],
            "total": 999, "per_class": {"unit": 999}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(out / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        # r39 (3): `--record` now runs the registration check first, so the stub's
        # fabricated 999 is caught on a generated file before the project's own
        # rows; either detail is the same rule tried (the answer must be counted)
        self.assertTrue("generated file" in answer["detail"]
                        or "rows" in answer["detail"], answer["detail"])


class JudgedByRows(Base):
    """r28: judged by `count_rows` — the corpus, and the project's own file.

    The module has its own counter; the corpus's `expected.json` is only an
    answer to compare with it, the marks only labels on rows that are stripped
    before a script sees them, and the project's answer must equal the counter
    field by field (which ends every buggy script that is right on the corpus).
    """

    BUGGY_LAST_CLASS = (
        "import json, sys\n"
        "classes = [one.strip() for one in open(sys.argv[2], encoding='utf-8')"
        " if one.strip()]\n"
        "rows = duplicate = contrary = unclassifiable = 0\n"
        "seen = {}\n"
        "for line in open(sys.argv[1], encoding='utf-8'):\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    rows += 1\n"
        "    try:\n"
        "        row = json.loads(line)\n"
        "    except (ValueError, RecursionError):\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    if not isinstance(row, dict) or not all(\n"
        "            row.get(key) for key in ('id', 'class', 'result')):\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    seen.setdefault(row['id'], []).append(row)\n"
        "per_class = {}\n"
        "for group in seen.values():\n"
        "    if len(group) > 1:\n"
        "        duplicate += len(group) - 1\n"
        "    if len({one['result'] for one in group}) > 1:\n"
        "        contrary += 1\n"
        "    elif group[-1]['class'] not in classes:\n"
        "        unclassifiable += 1\n"
        "    else:\n"
        "        name = group[-1]['class']\n"
        "        per_class[name] = per_class.get(name, 0) + 1\n"
        "print(json.dumps({'rows': rows, 'per_class': per_class,\n"
        "                  'duplicate': duplicate, 'contrary': contrary,\n"
        "                  'unclassifiable': unclassifiable,\n"
        "                  'total': sum(per_class.values())}))\n")

    def script(self, body, name="script.py"):
        path = self.folder() / name
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def rows_file(self, name, text):
        path = self.folder() / name
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def test_a_corpus_with_fake_marks_and_no_awkward_row_is_refused(self):
        # the r6 attack: plain rows labelled duplicate/contrary/unclassifiable —
        # the marks were trusted and the answer was never counted
        fake = corpus_copy(
            self.folder() / "fake",
            '{"id": "c1", "class": "unit", "result": "pass", "mark": "duplicate"}\n'
            '{"id": "c2", "class": "unit", "result": "pass", "mark": "contrary"}\n'
            '{"id": "c3", "class": "unit", "result": "nope", "mark": '
            '"unclassifiable"}\n'
            '{"id": "c4", "class": "unit", "result": "pass"}\n',
            {"schema": "bvh.counts.expected/1", "classes": ["unit"],
             "rows": 4, "per_class": {"unit": 1}, "total": 1,
             "duplicate": 1, "contrary": 1, "unclassifiable": 1})
        got = run_counts("--corpus", str(fake), "--script", str(GOOD),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_corpus_unfit")

    def test_the_projects_answer_must_equal_count_rows_field_by_field(self):
        # the script is right on the corpus and keeps the LAST duplicate's class:
        # a cross-class duplicate in the project's own file is counted wrong
        buggy = self.script(self.BUGGY_LAST_CLASS)
        rows = self.rows_file("project.jsonl",
                              '{"id": "p1", "class": "unit", "result": "pass"}\n'
                              '{"id": "p1", "class": "integration", "result": "pass"}\n')
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(buggy)},
            "rows": str(rows), "classes": ["unit", "integration"],
            "total": 1, "per_class": {"integration": 1}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(self.folder() / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("per_class", answer["detail"])

    def test_an_empty_rows_file_is_refused_with_its_counts(self):
        good = GOOD
        rows = self.rows_file("empty.jsonl", "")
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(good)},
            "rows": str(rows), "classes": ["unit"],
            "total": 0, "per_class": {}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "inputs_incomplete", answer)
        self.assertIn("input_empty", answer["detail"])
        self.assertEqual(answer["counts"]["failed"], 1, answer)

    def test_the_corpus_rows_as_the_projects_are_refused_by_digest(self):
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(GOOD)},
            "rows": str(CORPUS / "rows.jsonl"), "classes": ["unit",
                                                            "integration"],
            "total": 3, "per_class": {"unit": 2, "integration": 1}}),
            encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_record_invalid")

    def test_a_stated_script_sha256_that_is_not_the_scripts_is_refused(self):
        rows = self.rows_file("project.jsonl",
                              '{"id": "p1", "class": "unit", "result": "pass"}\n')
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1",
            "script": {"path": str(GOOD), "sha256": "0" * 64},
            "rows": str(rows), "classes": ["unit"],
            "total": 1, "per_class": {"unit": 1}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_record_invalid")


    def test_the_corpus_rows_by_content_not_by_bytes_are_refused(self):
        """1b: the markless copy is the corpus's content, and is no project's rows."""
        lines = (CORPUS / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        markless = []
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                markless.append(line)
                continue
            if isinstance(row, dict):
                row = {key: value for key, value in row.items() if key != "mark"}
                markless.append(json.dumps(row, sort_keys=True))
            else:
                markless.append(line)
        rows = self.rows_file("markless.jsonl", "\n".join(markless) + "\n")
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(GOOD)},
            "rows": str(rows), "classes": ["unit", "integration"],
            "total": 4, "per_class": {"unit": 3, "integration": 1},
            "duplicate": 2, "contrary": 1, "unclassifiable": 3}),
            encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_record_invalid")

    def test_the_corpus_rows_respaced_in_a_malformed_line_are_refused(self):
        """r48 (b): a malformed line is compared with every run of white space
        removed, so a copy with one space more is still the corpus's own rows."""
        lines = (CORPUS / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        markless = []
        changed = False
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                if not changed:
                    self.assertIn('"id": "c6"', line)
                    line = line.replace('"id": "c6"', '"id":  "c6"')
                    changed = True
                markless.append(line)
                continue
            if isinstance(row, dict):
                row = {key: value for key, value in row.items() if key != "mark"}
                markless.append(json.dumps(row, sort_keys=True))
            else:
                markless.append(line)
        self.assertTrue(changed, "no malformed line in the corpus to respace")
        rows = self.rows_file("respaced.jsonl", "\n".join(markless) + "\n")
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(GOOD)},
            "rows": str(rows), "classes": ["unit", "integration"],
            "total": 4, "per_class": {"unit": 3, "integration": 1},
            "duplicate": 2, "contrary": 1, "unclassifiable": 3}),
            encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_record_invalid", answer)
        self.assertIn("by content", answer["detail"])

    def test_a_rows_file_of_blank_lines_is_refused_with_its_counts(self):
        """1c: no non-blank line is CTL-2's empty input, never a count of zero."""
        rows = self.rows_file("blank.jsonl", "\n\n")
        record = self.folder() / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "script": {"path": str(GOOD)},
            "rows": str(rows), "classes": ["unit"],
            "total": 0, "per_class": {}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "inputs_incomplete", answer)
        self.assertIn("input_empty", answer["detail"])
        self.assertEqual(answer["counts"]["failed"], 1, answer)


class OneCorpus(Base):
    """r30: one corpus, pinned by content; the script judged on generated rows."""

    def test_a_project_corpus_of_its_own_is_refused_by_name(self):
        """A fit corpus, built by a project, is not the harness's own."""
        import shutil
        folder = self.folder() / "own"
        shutil.copytree(str(CORPUS), str(folder))
        rows = (folder / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        rows.append('{"id": "c8", "class": "unit", "result": "pass"}')
        (folder / "rows.jsonl").write_text("\n".join(rows) + "\n",
                                           encoding="utf-8", newline="\n")
        expected = json.loads((folder / "expected.json").read_text(
            encoding="utf-8"))
        expected.update(rows=11, per_class={"unit": 4, "integration": 1},
                        total=5)
        (folder / "expected.json").write_text(json.dumps(expected),
                                              encoding="utf-8", newline="\n")
        got = run_counts("--corpus", str(folder), "--script", str(GOOD))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_corpus_unfit")
        self.assertIn("not this harness's control corpus", answer["detail"])

    def test_a_script_that_fails_a_generated_sequence_is_not_registered(self):
        """The corpus alone misses a cross-class duplicate and a contrary unknown."""
        buggy = self.folder() / "bug2.py"
        buggy.write_text(JudgedByRows.BUGGY_LAST_CLASS, encoding="utf-8",
                         newline="\n")
        got = run_counts("--corpus", str(CORPUS), "--script", str(buggy))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("generated file", answer["detail"])

    def test_the_shipped_script_counts_a_duplicate_of_an_undeclared_class(self):
        """r30 (3): the script added the duplicates to unclassifiable twice."""
        import counts
        rows = self.folder() / "dup-undeclared.jsonl"
        rows.write_text('{"id": "d1", "class": "unknown", "result": "pass"}\n'
                        '{"id": "d1", "class": "unknown", "result": "pass"}\n'
                        '{"id": "d2", "class": "unit", "result": "pass"}\n',
                        encoding="utf-8", newline="\n")
        lines = rows.read_text(encoding="utf-8").splitlines()
        want = counts.count_rows(lines, ["unit", "integration"])
        answer = counts.run_script(SHIPPED_SCRIPT, rows, ["unit", "integration"])
        self.assertEqual(answer, want)


class RowRule(JudgedByRows):
    """r43 (2), r45: the three judges read a row by one rule.

    `counts.count_rows`, the shipped `scripts/count_rows.py` and the corpus's own
    `count_rows.py` must agree on every row of the table below and on the whole
    control corpus: a `id`/`class`/`result` with no **visible** character (a
    space, a no-break space, a zero-width space, a Hangul filler) is
    unclassifiable, a JSON object with a duplicate key is unclassifiable, `NaN`
    is no JSON and its row is unclassifiable, and a result word is compared
    exactly (no list is documented; the plan's PUB-1a names none), so `"pass"`
    and `"PASS"` are two results -- a contrary. A row is split at LF only, so
    U+2028 inside a string leaves it one row.
    """

    ROWS = (
        '{"id": "r1", "class": "unit", "result": "pass"}',
        '{"id": "r2", "class": "unit", "result": "PASS"}',
        '{"id": "r3", "class": "unit", "result": "  "}',
        '{"id": "   ", "class": "unit", "result": "pass"}',
        '{"id": "r4", "class": "  ", "result": "pass"}',
        '{"id": "r5", "class": "unit", "result": "pass", "result": "fail"}',
        '{"id": "r6", "class": "unit", "result": "pass"}',
        '{"id": "r6", "class": "unit", "result": "PASS"}',
        '{"id": "r7", "class": "unit", "result": "pass"}',
        '{"id": "sep1", "class": "unit", "result": "pass", "note": "a\u2028b"}',
        '{"id": "nan1", "class": "unit", "result": "pass", "score": NaN}',
        '{"id": "\u200b", "class": "unit", "result": "pass"}',
        '{"id": "nbsp1", "class": "\u00a0", "result": "pass"}',
        '{"id": "filler1", "class": "unit", "result": "\u115f"}',
        '{"id": "\u2800", "class": "unit", "result": "\u2800"}',
        "\u200b",
        "\u2800",
    )

    def load(self, name, path):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, str(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_three_judges_agree_on_the_rule_table(self):
        import counts as counts_module
        lines = list(self.ROWS)
        classes = ["unit"]
        want = counts_module.count_rows(lines, classes)
        self.assertEqual(want, {"rows": 15, "per_class": {"unit": 4},
                                "duplicate": 1, "contrary": 1,
                                "unclassifiable": 9, "total": 4},
                         "r1, r2 (`PASS` is a word, not a non-word), r7 and the "
                         "U+2028 row count; r3, the blank id, r4, the "
                         "duplicate-key row, NaN, the zero-width id, the "
                         "no-break space class, the filler result and the "
                         "braille blank are unclassifiable; the two lines of "
                         "one invisible character are blank, not rows; r6's "
                         "pass/PASS pair is a contrary")
        shipped = self.load("shipped_count_rows",
                            HERE.parents[2] / "scripts" / "count_rows.py")
        self.assertEqual(shipped.count(lines, classes), want, "the shipped script")
        fixture = self.load("fixture_count_rows", CORPUS / "count_rows.py")
        rows = self.rows_file("rule.jsonl", "\n".join(lines) + "\n")
        self.assertEqual(fixture.tally(str(rows), classes), want,
                         "the corpus's own script")

    def test_the_line_splitter_is_lf_only(self):
        """r45 (1): one row ends at LF; a separator inside it is a character."""
        import counts as counts_module
        split = counts_module.lines_of
        self.assertEqual(split("a\u2028b\r\nc\r\n"), ["a\u2028b", "c"],
                         "U+2028 is no row end and the CR before the LF belongs "
                         "to the end")
        self.assertEqual(split("a\u2029b\u0085c\x0bd\x0ce"),
                         ["a\u2029b\u0085c\x0bd\x0ce"],
                         "U+2029, U+0085, VT and FF are characters inside a row")
        self.assertEqual(split(b"\xef\xbb\xbf{\"id\": 1}\n"), ['{"id": 1}'],
                         "a BOM is not text")
        self.assertEqual(split(""), [])
        self.assertEqual(split("x"), ["x"], "a last row without LF")
        self.assertEqual(split("a\r\nb\r\n"), ["a", "b"])
        self.assertEqual(split("a\r\nb\r"), ["a", "b\r"],
                         "a CR without an LF after it is a character")

    def test_a_field_without_a_visible_character_is_empty(self):
        """r45 (3), r48 (c): one rule -- Z*/C*, the ignorable set, U+2800."""
        import counts as counts_module
        for text, want in (("", False), (" ", False), ("\u00a0", False),
                           ("\u2028", False), ("\u200b", False),
                           ("\ufeff", False), ("\u115f", False),
                           ("\u3164", False), ("\u2800", False),
                           ("\u200b\u2800", False), ("a", True),
                           ("\u200ba", True), (" a ", True), ("\u2801", True)):
            with self.subTest(text=text):
                self.assertIs(counts_module.visible(text), want)

    def test_a_line_without_a_visible_character_is_a_blank_line(self):
        """r48 (a): a line of one invisible character is blank, not a row."""
        import counts as counts_module
        lines = ["\u200b", '{"id": "a", "class": "unit", "result": "pass"}',
                 "\u2800", "   ", '{"id": "b", "class": "unit", "result": "pass"}']
        self.assertEqual(counts_module.count_rows(lines, ["unit"]),
                         {"rows": 2, "per_class": {"unit": 2}, "duplicate": 0,
                          "contrary": 0, "unclassifiable": 0, "total": 2})

    def test_the_three_judges_agree_on_the_corpus(self):
        import counts as counts_module
        _folder, classes, rows, _expected = counts_module.read_corpus(CORPUS)
        lines = counts_module.lines_of(Path(rows).read_text(encoding="utf-8"))
        shipped = self.load("shipped_count_rows2",
                            HERE.parents[2] / "scripts" / "count_rows.py")
        fixture = self.load("fixture_count_rows2", CORPUS / "count_rows.py")
        want = counts_module.count_rows(lines, classes)
        self.assertEqual(shipped.count(lines, classes), want)
        self.assertEqual(fixture.tally(str(rows), classes), want)

    def test_the_generated_files_carry_the_row_rule(self):
        """r45 (3): every shape of the rule stands in the generated files too."""
        import counts as counts_module
        listed = counts_module.generated_files()
        all_lines = [one for lines, _classes in listed for one in lines]
        self.assertTrue([one for one in all_lines if '"result": "  "' in one],
                        "no generated row with a blank field")
        self.assertTrue([one for one in all_lines
                         if one.count('"result"') == 2],
                        "no generated row with a duplicate key")
        self.assertTrue([one for one in all_lines if '"result": "PASS"' in one],
                        "no generated row with a differently cased result")
        parsed = []
        for one in all_lines:
            try:
                parsed.append(json.loads(one, parse_constant=lambda name: None))
            except ValueError:
                continue
        self.assertTrue([one for one in parsed if isinstance(one, dict)
                         and "\u2028" in str(one.get("note") or "")],
                        "no generated row with U+2028 inside a string")
        self.assertTrue([one for one in all_lines if "NaN" in one],
                        "no generated row with a non-JSON constant")
        for key, value in (("id", "\u200b"), ("class", "\u00a0"),
                           ("result", "\u115f"), ("id", "\u2800"),
                           ("result", "\u2800")):
            with self.subTest(field=key, value=value):
                self.assertTrue(
                    [one for one in parsed if isinstance(one, dict)
                     and one.get(key) == value],
                    "no generated row whose %s has no visible character" % key)
        self.assertTrue([one for one in all_lines
                         if one and not counts_module.visible(one)],
                        "no generated line without a visible character")
        self.assertTrue(counts_module.GENERATED_ROW_RULE)

    def test_every_good_embedded_script_is_the_shipped_one(self):
        """r45 (4): each seed/twin holding the good script holds the shipped one.

        The registry copies the script the control's clean side runs; it must be
        `scripts/count_rows.py` itself, so the row rule cannot be right in the
        module and stale in a seed. The two deliberately broken seeds are named,
        and any copy that is neither in that set nor equal to the shipped script
        fails.
        """
        root = HERE.parents[2]
        registry = json.loads(
            (root / "docs" / "controls" / "registry" /
             "packages__arguspilot__counts.json").read_text(encoding="utf-8"))
        shipped = (root / "scripts" / "count_rows.py").read_text(
            encoding="utf-8").replace("\r\n", "\n")
        broken = {("s10-count-mis-total", "seed"),
                  ("s10-count-script-failed", "seed")}
        good = {("s10-count-no-script", "twin"),
                ("s10-count-mis-total", "twin"),
                ("s10-count-script-failed", "twin"),
                ("s10-count-corpus-unfit", "seed"),
                ("s10-count-corpus-unfit", "twin")}
        equal = set()
        for control in registry["controls"]:
            for part in ("seed", "twin"):
                files = (control.get(part) or {}).get("files") or {}
                if "count.py" not in files:
                    continue
                where = (control["id"], part)
                if where in broken:
                    continue
                self.assertEqual(files["count.py"].replace("\r\n", "\n"), shipped,
                                 "%s/%s carries its own script"
                                 % (control["id"], part))
                equal.add(where)
        self.assertEqual(equal, good,
                         "the set of good embedded copies changed: one copy is "
                         "neither named broken nor equal to the shipped script")


class GeneratedSet(JudgedByRows):
    """r39 (2)/(3): the generated set is wider, and both doors run one check.

    The generated files draw their class names from `GENERATED_CLASSES` (never
    only the corpus' two) and include a JSON line that is no object and a row
    whose fields are no text, so a script that hardcodes the class list or skips
    its type checks is caught. `--record` runs the same check as `--script`.
    """

    IGNORE_CLASSES = (
        "import json, sys\n"
        "classes = ['unit', 'integration']\n"
        "ids = {}\n"
        "unclassifiable = duplicates = rows = 0\n"
        "for line in open(sys.argv[1], encoding='utf-8'):\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    rows += 1\n"
        "    try:\n"
        "        row = json.loads(line)\n"
        "    except ValueError:\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    if not isinstance(row, dict) or not all(\n"
        "            isinstance(row.get(key), str) and row.get(key)\n"
        "            for key in ('id', 'class', 'result')):\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    known = ids.get(row['id'])\n"
        "    if known is None:\n"
        "        ids[row['id']] = {'class': row['class'],\n"
        "                          'results': {row['result']}}\n"
        "        continue\n"
        "    duplicates += 1\n"
        "    known['results'].add(row['result'])\n"
        "contrary = 0\n"
        "per_class = {}\n"
        "for one in ids.values():\n"
        "    if len(one['results']) > 1:\n"
        "        contrary += 1\n"
        "    elif one['class'] not in classes:\n"
        "        unclassifiable += 1\n"
        "    else:\n"
        "        per_class[one['class']] = per_class.get(one['class'], 0) + 1\n"
        "print(json.dumps({'rows': rows, 'per_class': per_class,\n"
        "                  'duplicate': duplicates, 'contrary': contrary,\n"
        "                  'unclassifiable': unclassifiable,\n"
        "                  'total': sum(per_class.values())}))\n")

    NONSTRING = (
        "import json, sys\n"
        "classes = [one.strip() for one in open(sys.argv[2], encoding='utf-8')"
        " if one.strip()]\n"
        "ids = {}\n"
        "unclassifiable = duplicates = rows = 0\n"
        "for line in open(sys.argv[1], encoding='utf-8'):\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    rows += 1\n"
        "    row = json.loads(line)\n"
        "    if not all(row.get(key) for key in ('id', 'class', 'result')):\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    known = ids.get(row['id'])\n"
        "    if known is None:\n"
        "        ids[row['id']] = {'class': row['class'],\n"
        "                          'results': {row['result']}}\n"
        "        continue\n"
        "    duplicates += 1\n"
        "    known['results'].add(row['result'])\n"
        "contrary = 0\n"
        "per_class = {}\n"
        "for one in ids.values():\n"
        "    if len(one['results']) > 1:\n"
        "        contrary += 1\n"
        "    elif one['class'] not in classes:\n"
        "        unclassifiable += 1\n"
        "    else:\n"
        "        per_class[one['class']] = per_class.get(one['class'], 0) + 1\n"
        "print(json.dumps({'rows': rows, 'per_class': per_class,\n"
        "                  'duplicate': duplicates, 'contrary': contrary,\n"
        "                  'unclassifiable': unclassifiable,\n"
        "                  'total': sum(per_class.values())}))\n")

    def test_a_script_that_never_reads_the_class_list_is_refused(self):
        """Hardcoding the corpus' two names is caught by a file naming others."""
        script = self.script(self.IGNORE_CLASSES, "bug_ignore_cls.py")
        got = run_counts("--corpus", str(CORPUS), "--script", str(script))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("generated file", answer["detail"])

    def test_a_script_without_type_checks_is_refused(self):
        """A line that is no object and a row of non-text fields are generated."""
        script = self.script(self.NONSTRING, "bug_nonstring.py")
        got = run_counts("--corpus", str(CORPUS), "--script", str(script))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertIn(answer["code"], ("count_mis_total", "count_script_failed"))

    FOLD = (
        "import json, sys\n"
        "import unicodedata\n"
        "classes = [@CLASS@ for one in open(sys.argv[2], encoding='utf-8')"
        " if one.strip()]\n"
        "ids = {}\n"
        "unclassifiable = duplicates = rows = 0\n"
        "for line in open(sys.argv[1], encoding='utf-8'):\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    rows += 1\n"
        "    try:\n"
        "        row = json.loads(line)\n"
        "    except ValueError:\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    if not isinstance(row, dict) or not all(\n"
        "            isinstance(row.get(key), str) and row.get(key)\n"
        "            for key in ('id', 'class', 'result')):\n"
        "        unclassifiable += 1\n"
        "        continue\n"
        "    key = @KEY@\n"
        "    name = @NAME@\n"
        "    known = ids.get(key)\n"
        "    if known is None:\n"
        "        ids[key] = {'class': name, 'results': {row['result']}}\n"
        "        continue\n"
        "    duplicates += 1\n"
        "    known['results'].add(row['result'])\n"
        "contrary = 0\n"
        "per_class = {}\n"
        "for one in ids.values():\n"
        "    if len(one['results']) > 1:\n"
        "        contrary += 1\n"
        "    elif one['class'] not in classes:\n"
        "        unclassifiable += 1\n"
        "    else:\n"
        "        per_class[one['class']] = per_class.get(one['class'], 0) + 1\n"
        "print(json.dumps({'rows': rows, 'per_class': per_class,\n"
        "                  'duplicate': duplicates, 'contrary': contrary,\n"
        "                  'unclassifiable': unclassifiable,\n"
        "                  'total': sum(per_class.values())}))\n")

    def fold_script(self, key="row['id']", name="row['class']",
                    classes="one.strip()", filename="fold.py"):
        """The reference count with one fold applied where a script might apply it."""
        body = (self.FOLD.replace("@KEY@", key).replace("@NAME@", name)
                .replace("@CLASS@", classes))
        return self.script(body, filename)

    def test_a_script_that_folds_any_id_shape_is_refused(self):
        """r42 (1): ids that differ only in case, spaces, Unicode form or a
        leading zero are two representatives, and a script that folds them makes
        one."""
        folds = {
            "case": ("row['id'].lower()", "row['class']"),
            "space": ("row['id'].strip()", "row['class']"),
            "unicode": ("unicodedata.normalize('NFC', row['id'])",
                        "row['class']"),
            "zero": ("row['id'].lstrip('0') or '0'", "row['class']"),
        }
        for label, (key, name) in folds.items():
            with self.subTest(fold=label):
                script = self.fold_script(key, name, "one.strip()",
                                          "fold-%s.py" % label)
                got = run_counts("--corpus", str(CORPUS), "--script",
                                 str(script))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                answer = report(got)
                self.assertEqual(answer["code"], "count_mis_total")
                self.assertIn("generated file", answer["detail"])

    def test_a_script_that_folds_a_class_name_is_refused(self):
        """r42 (1): class names differ only in case or in Unicode form too."""
        folds = {
            "case": ("row['class'].lower()", "one.strip().lower()"),
            "unicode": ("unicodedata.normalize('NFC', row['class'])",
                        "unicodedata.normalize('NFC', one.strip())"),
        }
        for label, (name, classes) in folds.items():
            with self.subTest(fold=label):
                script = self.fold_script("row['id']", name, classes,
                                          "fold-class-%s.py" % label)
                got = run_counts("--corpus", str(CORPUS), "--script",
                                 str(script))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                answer = report(got)
                self.assertEqual(answer["code"], "count_mis_total")
                self.assertIn("generated file", answer["detail"])

    def test_the_generated_files_draw_class_names_and_awkward_rows(self):
        import counts
        listed = counts.generated_files()
        self.assertTrue(listed)
        self.assertTrue({tuple(classes) for _lines, classes in listed}
                        - {("unit", "integration")},
                        "the generated files only ever name the corpus' classes")
        self.assertIn("not-object", counts.GENERATED_SHAPES)
        self.assertIn("nonstring", counts.GENERATED_SHAPES)
        self.assertTrue(counts.GENERATED_ID_PAIRS)
        self.assertTrue(counts.GENERATED_CLASS_PAIRS)

    def record(self, script, rows, classes, **over):
        body = {"schema": "bvh.counts.record/1",
                "script": {"path": str(script)}, "rows": str(rows),
                "classes": list(classes), "total": 1,
                "per_class": {classes[0]: 1}}
        body.update(over)
        path = self.folder() / "count.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def test_the_record_door_runs_the_same_generated_check(self):
        """r39 (3): an unregisterable script cannot register through --record."""
        buggy = self.script(JudgedByRows.BUGGY_LAST_CLASS, "bug2.py")
        rows = self.rows_file("project.jsonl",
                              '{"id": "p1", "class": "unit", "result": "pass"}\n')
        record = self.record(buggy, rows, ["unit"])
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("generated file", answer["detail"])

    def test_a_bom_only_rows_file_is_an_empty_input(self):
        """r39 (3): a BOM and blanks is CTL-2's empty input, never one row."""
        rows = self.folder() / "bom.jsonl"
        rows.write_bytes(b"\xef\xbb\xbf\n")
        record = self.record(GOOD, rows, ["unit"], total=0, per_class={})
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "inputs_incomplete")

    def test_the_record_door_reads_a_separator_row_as_one_row(self):
        """r45 (1): U+2028 inside a string is no row end -- one row, counted."""
        rows = self.rows_file("sep.jsonl",
                              '{"id": "s1", "class": "unit", "result": "pass", '
                              '"note": "a\u2028b"}\n')
        record = self.record(GOOD, rows, ["unit"])
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(report(got)["ok"])

    def test_the_record_door_refuses_a_nan_row(self):
        """r45 (2): NaN is no JSON -- the row is unclassifiable, not counted."""
        rows = self.rows_file(
            "nan.jsonl", '{"id": "n1", "class": "unit", "result": "pass", '
                         '"score": NaN}\n')
        record = self.record(GOOD, rows, ["unit"])
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_mis_total")

    def test_the_record_door_refuses_an_invisible_id(self):
        """r45 (3): an id of one zero-width space names nothing."""
        rows = self.rows_file(
            "invisible.jsonl",
            '{"id": "\u200b", "class": "unit", "result": "pass"}\n')
        record = self.record(GOOD, rows, ["unit"])
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_mis_total")

    def test_the_record_door_refuses_a_braille_blank_field(self):
        """r48 (c): U+2800 draws nothing, so the row names nothing."""
        rows = self.rows_file(
            "braille.jsonl",
            '{"id": "\u2800", "class": "unit", "result": "\u2800"}\n')
        record = self.record(GOOD, rows, ["unit"])
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(report(got)["code"], "count_mis_total")

    def test_a_rows_file_of_invisible_lines_is_an_empty_input(self):
        """r48 (a): a file of lines with no visible character is empty input."""
        rows = self.folder() / "invisible-lines.jsonl"
        rows.write_bytes("\u200b\n\u2800\n".encode("utf-8"))
        record = self.record(GOOD, rows, ["unit"], total=0, per_class={})
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "inputs_incomplete", answer)
        self.assertIn("input_empty", answer["detail"])

    def test_an_invisible_line_between_rows_is_no_row(self):
        """r48 (a): a line of one invisible character is blank, not a row."""
        rows = self.rows_file(
            "between.jsonl",
            '{"id": "p1", "class": "unit", "result": "pass"}\n'
            "\u200b\n"
            '{"id": "p2", "class": "unit", "result": "pass"}\n')
        record = self.record(GOOD, rows, ["unit"], total=2,
                             per_class={"unit": 2}, unclassifiable=0)
        got = run_counts("--corpus", str(CORPUS), "--record", str(record))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(report(got)["ok"])


if __name__ == "__main__":
    unittest.main()
