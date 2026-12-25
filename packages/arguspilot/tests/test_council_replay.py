"""COU-2 on recorded outputs: the cap, the extra read, the clean round, the
chair, text-bound hashes and rows that agree with plan_digest in every ending.
The cases are SYNTHESIZED with invented text (S-FX records no round-cap case)."""
import json
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import council  # noqa: E402

CORPUS = Path(__file__).resolve().parents[1] / "replay_corpus" / "council"
ROUND_CAP = CORPUS / "round-cap.json"
CLEAN = CORPUS / "clean-round.json"
CLEAN_DOC = json.loads(CLEAN.read_text(encoding="utf-8"))
CAP_DOC = json.loads(ROUND_CAP.read_text(encoding="utf-8"))
TEXT_A = CLEAN_DOC["text_lines"]
TEXT_B = CAP_DOC["final_text_lines"]
A = CLEAN_DOC["artifact"]["sha256"]
B = council.hash_text(TEXT_B)
ANSWER = [2, 4]


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def opener(path):
    return council.RecordedOpener(council._recorded(path))


def opener_for(document):
    replies = {}
    for index, round_doc in enumerate(document["rounds"]):
        for rid, item in round_doc["replies"].items():
            replies[("review", index + 1, rid)] = [item]
    chair = document.get("chair")
    if chair and document.get("chair_reply"):
        replies[("chair", 0, chair["id"])] = [
            {"type": "chair", "reply": document["chair_reply"]}]
    if document.get("extra_reply"):
        replies[("extra", len(document["rounds"]),
                 document["reviewers"][0]["id"])] = [document["extra_reply"]]
    return council.RecordedOpener(replies)


def seed_plans(db_path, hashes):
    from ledger import Ledger
    led = Ledger.create(db_path)
    conn = led.connection()
    led.create_mission(conn, "mission-1", "an invented mission")
    led.create_ticket(conn, "T-1", "an invented ticket", mission_id="mission-1")
    for sha in sorted(set(hashes)):
        led.record_plan(conn, "plan-" + sha[:8], "T-1", "locator", sha,
                        state="VERIFIED")
    return led, conn


def hashes_of(document):
    values = [council.hash_text(round_doc["text_lines"])
              for round_doc in document["rounds"]]
    if document.get("final_text_lines"):
        values.append(council.hash_text(document["final_text_lines"]))
    elif values:
        values.append(values[-1])
    return values


def rows_of(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT round_no, artifact_hash, verdict, reviewer_count "
        "FROM plan_rounds ORDER BY rowid")]


def run_in(scratch, document, transport):
    db = str(Path(scratch) / "control.db")
    led, conn = seed_plans(db, hashes_of(document))
    ledger, conn2, writer = council._open_rows(db, "T-1")
    record = council.run_case(document, transport, rows=writer)
    rows = rows_of(conn2)
    answer = led.plan_digest(conn, "T-1")
    conn.close()
    conn2.close()
    return record, rows, answer


def rev(rid, sha, verdict="PASS", findings=None, model=None):
    return {"type": "review", "review": {
        "reviewer_id": rid, "artifact_sha256": sha, "verdict": verdict,
        "findings": findings or [], "contradiction_lines": list(ANSWER),
        "model": model or ("model-%s" % rid[1:]), "route": "primary"}}


def fnd(fid):
    return {"id": fid, "class": "tests", "severity": "blocker",
            "claim": {"kind": "root_cause", "text": "a defect",
                      "falsifier": "run the seed and show it red"}}


def e7_case():
    return {
        "schema": "bvh.council.case/1", "case_id": "e7", "synthesized": True,
        "seed": 0,
        "artifact": {"kind": "plan", "tier": "T3", "sha256": A},
        "author": {"id": "author-1", "family": "family-a"},
        "reviewers": [
            {"id": "r1", "model": "model-1", "route": "primary",
             "chain": [{"model": "model-1", "family": "family-b"}]},
            {"id": "r2", "model": "model-2", "route": "primary",
             "chain": [{"model": "model-2", "family": "family-c"}]},
            {"id": "r3", "model": "model-3", "route": "primary",
             "chain": [{"model": "model-3", "family": "family-a"}]}],
        "chair": {"id": "chair-1", "model": "model-chair", "route": "primary",
                  "chain": [{"model": "model-chair", "family": "family-z"}]},
        "text_lines": TEXT_A,
        "contradiction": {"id": "cx", "line": 2,
                          "statement": "Invented planted line."},
        "rounds": [
            {"text_lines": TEXT_A, "artifact_sha256": A, "replies": {
                "r1": rev("r1", A, "FAIL", [fnd("f1")]),
                "r2": rev("r2", A), "r3": rev("r3", A)}},
            {"text_lines": TEXT_B, "artifact_sha256": B, "replies": {
                "r1": rev("r1", B), "r2": rev("r2", B),
                "r3": rev("r3", B)}}],
        "final_text_lines": TEXT_B, "final_artifact_sha256": B,
        "chair_reply": {"summary": "invented", "dissent": [],
                        "model": "model-chair", "route": "primary"},
    }


class Cap(unittest.TestCase):
    def test_the_replay_stops_at_the_cap_with_summary_and_dissent(self):
        transport = opener(ROUND_CAP)
        record = council.run_case(load(ROUND_CAP), transport)
        self.assertEqual(record["rounds_run"], 2)
        self.assertEqual(record["calls"], 8)
        self.assertEqual(record["calls"], len(transport.calls))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertEqual(record["action"], "REDESIGN")
        self.assertTrue(record["chair"]["summary"])
        self.assertTrue(record["chair"]["dissent"])
        self.assertEqual(sorted(f["id"] for f in record["open_findings"]),
                         ["f-1", "f-2", "f-3"])

    def test_one_extra_read_of_an_unread_change_then_not_converged(self):
        transport = opener(ROUND_CAP)
        record = council.run_case(load(ROUND_CAP), transport)
        self.assertEqual(record["extra_read"]["artifact_sha256"], B)
        seen_extra = False
        for call in transport.calls:
            if call[0] == "extra":
                seen_extra = True
                continue
            if seen_extra:
                self.assertEqual(call[0], "chair", call)

    def test_the_rounds_and_calls_are_counted_not_taken_from_the_record(self):
        transport = opener(ROUND_CAP)
        record = council.run_case(load(ROUND_CAP), transport)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "review"), 6)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "extra"), 1)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "chair"), 1)


class Clean(unittest.TestCase):
    def test_a_clean_round_ends_the_loop(self):
        transport = opener(CLEAN)
        record = council.run_case(load(CLEAN), transport)
        self.assertEqual(record["rounds_run"], 1)
        self.assertEqual(record["calls"], 4)
        self.assertEqual(record["verdict"], "PASS")
        self.assertIsNone(record["extra_read"])

    def test_a_clean_pass_rows_and_plan_digest_agree(self):
        with tempfile.TemporaryDirectory(prefix="council-clean-") as scratch:
            record, rows, answer = run_in(scratch, load(CLEAN), opener(CLEAN))
            self.assertEqual(record["verdict"], "PASS")
            self.assertEqual([row[2] for row in rows], ["PASS"])
            self.assertEqual(rows[0][1], A)
            self.assertEqual(answer, A)
            self.assertEqual(record["rows"][0]["artifact_sha256"], A)


class Chair(unittest.TestCase):
    def test_a_clean_round_behind_a_failed_chair_is_not_converged(self):
        document = load(CLEAN)
        document.pop("chair_reply")
        with tempfile.TemporaryDirectory(prefix="council-chair-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document))
            self.assertEqual(record["verdict"], "NOT CONVERGED")
            self.assertEqual([row[2] for row in rows], ["NOT CONVERGED"])
            self.assertIsNone(answer)

    def test_a_clean_round_behind_a_working_chair_on_the_new_text_has_no_pass(self):
        document = load(CLEAN)
        document["final_text_lines"] = TEXT_B
        document["final_artifact_sha256"] = B
        extra = rev("r1", B)
        document["extra_reply"] = extra
        with tempfile.TemporaryDirectory(prefix="council-chair-b-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document))
            self.assertEqual(record["verdict"], "NOT CONVERGED")
            self.assertEqual([row[2] for row in rows], ["NOT CONVERGED"])
            self.assertEqual(rows[0][1], B)
            self.assertIsNone(answer)


class E7(unittest.TestCase):
    def test_a_failed_first_text_then_a_clean_second_text_passes_on_the_second(self):
        document = e7_case()
        with tempfile.TemporaryDirectory(prefix="council-e7-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document))
            self.assertEqual(record["verdict"], "PASS")
            self.assertEqual(answer, B)
            by_plan = {}
            for row in rows:
                by_plan.setdefault(row[1], []).append(row[2])
            self.assertEqual(by_plan[A], ["FAIL"])
            self.assertEqual(by_plan[B], ["PASS"])


class Void(unittest.TestCase):
    def test_all_failures_write_void_rows_and_no_pass(self):
        document = load(CLEAN)
        timeout = {"text_lines": TEXT_A, "artifact_sha256": A, "replies": {
            "r1": {"type": "timeout"}, "r2": {"type": "timeout"},
            "r3": {"type": "timeout"}}}
        document["rounds"] = [dict(timeout), dict(timeout)]
        document["final_text_lines"] = TEXT_A
        document["final_artifact_sha256"] = A
        with tempfile.TemporaryDirectory(prefix="council-void-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document))
            self.assertEqual(record["verdict"], "VOID")
            self.assertEqual({row[2] for row in rows}, {"VOID"})
            self.assertIsNone(answer)


class Preflight(unittest.TestCase):
    def test_a_hash_with_no_plan_is_refused_before_the_first_call(self):
        with tempfile.TemporaryDirectory(prefix="council-noplan-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plans(db, [A])
            ledger, conn2, writer = council._open_rows(db, "T-1")
            transport = opener(ROUND_CAP)
            with self.assertRaises(council.CouncilRefused) as caught:
                council.run_case(load(ROUND_CAP), transport, rows=writer)
            self.assertEqual(caught.exception.code, "council_plan_missing")
            self.assertEqual(transport.calls, [])
            conn.close()
            conn2.close()

    def test_a_second_run_refuses_before_the_first_call(self):
        with tempfile.TemporaryDirectory(prefix="council-twice-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plans(db, [A, B])
            ledger, conn2, writer = council._open_rows(db, "T-1")
            council.run_case(load(ROUND_CAP), opener(ROUND_CAP), rows=writer)
            before = rows_of(conn2)
            ledger2, conn3, writer2 = council._open_rows(db, "T-1")
            transport = opener(ROUND_CAP)
            with self.assertRaises(council.CouncilRefused) as caught:
                council.run_case(load(ROUND_CAP), transport, rows=writer2)
            self.assertEqual(caught.exception.code, "council_rows_exist")
            self.assertEqual(transport.calls, [])
            self.assertEqual(rows_of(conn2), before)
            for item in (conn, conn2, conn3):
                item.close()

    def test_a_lock_after_the_calls_is_its_own_code_and_the_record_is_printed(self):
        class LockRows(council._Rows):
            def flush(self):
                raise council.CouncilRefused(council.COUNCIL_LOCK_HELD,
                                             "simulated lock")

        with tempfile.TemporaryDirectory(prefix="council-lock-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plans(db, [A, B])
            rows = LockRows(led, conn, "T-1")
            transport = opener(ROUND_CAP)
            record = council.run_case(load(ROUND_CAP), transport, rows=rows)
            self.assertGreater(len(transport.calls), 0)
            self.assertEqual(record["verdict"], "NOT CONVERGED")
            self.assertEqual(record["write_failed"]["code"], "council_lock_held")
            self.assertEqual(rows_of(conn), [])
            conn.close()

    def test_a_locked_ledger_is_refused_before_the_first_call(self):
        import sqlite3
        with tempfile.TemporaryDirectory(prefix="council-locked-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plans(db, [A, B])
            conn.close()
            blocker = sqlite3.connect(db)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                ledger, conn2, writer = council._open_rows(db, "T-1")
                transport = opener(ROUND_CAP)
                with self.assertRaises(council.CouncilRefused) as caught:
                    council.run_case(load(ROUND_CAP), transport, rows=writer)
                self.assertEqual(caught.exception.code, "council_lock_held")
                self.assertEqual(transport.calls, [])
                conn2.close()
            finally:
                blocker.rollback()
                blocker.close()

    def test_a_saved_record_can_be_written_without_a_call(self):
        with tempfile.TemporaryDirectory(prefix="council-write-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plans(db, [A, B])
            record = council.run_case(load(ROUND_CAP), opener(ROUND_CAP))
            conn.close()
            path = Path(scratch) / "record.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            run = run_module("council.py", "write", "--record", str(path),
                             "--db", db, "--ticket", "T-1")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            reopened, conn4, _ = council._open_rows(db, "T-1")
            self.assertEqual(len(rows_of(conn4)), 3)
            conn4.close()
            run = run_module("council.py", "write", "--record", str(path),
                             "--db", db, "--ticket", "T-1")
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"],
                             "council_rows_exist")


class Cli(unittest.TestCase):
    def test_the_replay_entry_point_reads_a_recorded_case(self):
        run = run_module("council.py", "replay", "--case", str(CLEAN))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertEqual(answer["verdict"], "PASS")
        self.assertEqual(answer["rounds_run"], 1)

    def test_an_unreadable_case_is_a_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="council-bad-") as scratch:
            path = Path(scratch) / "half.json"
            path.write_text("{\"artifact\": ", encoding="utf-8")
            run = run_module("council.py", "replay", "--case", str(path))
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"],
                             "council_case_refused")

    def test_a_case_that_states_a_wrong_count_is_refused(self):
        run = run_module("council.py", "replay", "--case",
                         str(CORPUS / "wrong-count.json"))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"],
                         "council_replay_mismatch")

    def test_a_case_that_states_no_expected_numbers_is_refused(self):
        document = load(CLEAN)
        document.pop("expected")
        with tempfile.TemporaryDirectory(prefix="council-noexp-") as scratch:
            path = Path(scratch) / "case.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            run = run_module("council.py", "replay", "--case", str(path))
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"],
                             "council_replay_mismatch")

    def test_an_empty_expected_is_refused(self):
        document = load(CLEAN)
        document["expected"] = {}
        with tempfile.TemporaryDirectory(prefix="council-emptexp-") as scratch:
            path = Path(scratch) / "case.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            run = run_module("council.py", "replay", "--case", str(path))
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"],
                             "council_replay_mismatch")


if __name__ == "__main__":
    unittest.main()
