"""COU-2 on recorded outputs: the cap, the extra read, the clean round, the
chair, and the rows/plan_digest agreement in every ending. The cases are
SYNTHESIZED with invented text (S-FX records no round-cap case)."""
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
A = "a" * 64
B = "b" * 64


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


def seed_plan(db_path, digest=A):
    from ledger import Ledger
    led = Ledger.create(db_path)
    conn = led.connection()
    led.create_mission(conn, "mission-1", "an invented mission")
    led.create_ticket(conn, "T-1", "an invented ticket", mission_id="mission-1")
    led.record_plan(conn, "plan-1", "T-1", "invented:notes:1", digest,
                    state="VERIFIED")
    return led, conn


def rows_of(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT round_no, artifact_hash, verdict, reviewer_count "
        "FROM plan_rounds ORDER BY round_no")]


def run_in(scratch, document, transport, digest=None):
    db = str(Path(scratch) / "control.db")
    led, conn = seed_plan(db, digest or document["final_artifact_sha256"])
    ledger, conn2, writer = council._open_rows(db, "plan-1")
    record = council.run_case(document, transport, rows=writer)
    rows = rows_of(conn2)
    answer = led.plan_digest(conn, "T-1")
    conn.close()
    conn2.close()
    return record, rows, answer


class Cap(unittest.TestCase):
    def test_the_replay_stops_at_the_cap_with_summary_and_dissent(self):
        document = load(ROUND_CAP)
        transport = opener(ROUND_CAP)
        record = council.run_case(document, transport)
        self.assertEqual(record["rounds_run"], 2)
        self.assertEqual(record["calls"], 8)
        self.assertEqual(record["calls"], len(transport.calls))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertEqual(record["action"], "REDESIGN")
        self.assertTrue(record["chair"]["summary"])
        self.assertTrue(record["chair"]["dissent"])
        self.assertFalse(record["holds_approval"])
        self.assertEqual(sorted(f["id"] for f in record["open_findings"]),
                         ["f-1", "f-2", "f-3"])

    def test_one_extra_read_of_an_unread_change_then_not_converged(self):
        document = load(ROUND_CAP)
        transport = opener(ROUND_CAP)
        record = council.run_case(document, transport)
        self.assertIsNotNone(record["extra_read"])
        self.assertEqual(record["extra_read"]["artifact_sha256"], B)
        seen_extra = False
        for call in transport.calls:
            if call[0] == "extra":
                seen_extra = True
                continue
            if seen_extra:
                self.assertEqual(call[0], "chair", call)

    def test_the_rounds_and_calls_are_counted_not_taken_from_the_record(self):
        document = load(ROUND_CAP)
        transport = opener(ROUND_CAP)
        record = council.run_case(document, transport)
        self.assertEqual(len(record["rounds"]), 2)
        self.assertEqual(len(transport.calls), 8)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "review"), 6)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "extra"), 1)
        self.assertEqual(sum(1 for c in transport.calls if c[0] == "chair"), 1)


class Clean(unittest.TestCase):
    def test_a_clean_round_ends_the_loop(self):
        document = load(CLEAN)
        transport = opener(CLEAN)
        record = council.run_case(document, transport)
        self.assertEqual(record["rounds_run"], 1)
        self.assertEqual(record["calls"], 4)
        self.assertEqual(record["verdict"], "PASS")
        self.assertIsNone(record["extra_read"])
        self.assertEqual(record["action"], "NONE")

    def test_a_clean_pass_rows_and_plan_digest_agree(self):
        document = load(CLEAN)
        with tempfile.TemporaryDirectory(prefix="council-clean-") as scratch:
            record, rows, answer = run_in(scratch, document, opener(CLEAN))
            self.assertEqual(record["verdict"], "PASS")
            self.assertEqual([row[2] for row in rows], ["PASS"])
            self.assertEqual(rows[0][1], A)
            self.assertEqual(answer, A)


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


class Changed(unittest.TestCase):
    def test_a_changed_text_after_a_clean_round_is_never_a_pass(self):
        document = load(CLEAN)
        document["final_artifact_sha256"] = B
        reply = document["chair_reply"]
        document["chair_reply"] = dict(reply)
        extra = load(CLEAN)["rounds"][0]["replies"]["r1"]
        extra = dict(extra)
        extra["review"] = dict(extra["review"])
        extra["review"]["artifact_sha256"] = B
        document["extra_reply"] = extra
        transport = opener_for(document)
        record = council.run_case(document, transport)
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertEqual(record["extra_read"]["artifact_sha256"], B)
        with tempfile.TemporaryDirectory(prefix="council-b-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document), digest=B)
            self.assertEqual([row[2] for row in rows],
                             ["PASS", "NOT CONVERGED"])
            self.assertEqual(rows[0][1], A)
            self.assertEqual(rows[-1][1], B)
            self.assertIsNone(answer)
        with tempfile.TemporaryDirectory(prefix="council-a-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document), digest=A)
            self.assertEqual(answer, A)


class Void(unittest.TestCase):
    def test_all_failures_write_void_rows_and_no_pass(self):
        document = load(CLEAN)
        timeout = {"artifact_sha256": A, "replies": {
            "r1": {"type": "timeout"}, "r2": {"type": "timeout"},
            "r3": {"type": "timeout"}}}
        document["rounds"] = [dict(timeout), dict(timeout)]
        with tempfile.TemporaryDirectory(prefix="council-void-") as scratch:
            record, rows, answer = run_in(scratch, document,
                                          opener_for(document))
            self.assertEqual(record["verdict"], "VOID")
            self.assertEqual({row[2] for row in rows}, {"VOID"})
            self.assertEqual(rows[-1][2], "VOID")
            self.assertIsNone(answer)


class Rows(unittest.TestCase):
    def test_the_cap_writes_rounds_and_a_not_converged_result(self):
        with tempfile.TemporaryDirectory(prefix="council-cap-") as scratch:
            record, rows, answer = run_in(scratch, load(ROUND_CAP),
                                          opener(ROUND_CAP), digest=B)
            self.assertEqual([row[0] for row in rows], [1, 2, 3])
            self.assertEqual([row[2] for row in rows],
                             ["FAIL", "FAIL", "NOT CONVERGED"])
            self.assertEqual(rows[-1][1], B)
            self.assertIsNone(answer)

    def test_a_second_run_refuses_and_leaves_the_rows(self):
        with tempfile.TemporaryDirectory(prefix="council-twice-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plan(db, B)
            ledger, conn2, writer = council._open_rows(db, "plan-1")
            council.run_case(load(ROUND_CAP), opener(ROUND_CAP), rows=writer)
            before = rows_of(conn2)
            ledger2, conn3, writer2 = council._open_rows(db, "plan-1")
            with self.assertRaises(council.CouncilRefused) as caught:
                council.run_case(load(ROUND_CAP), opener(ROUND_CAP),
                                 rows=writer2)
            self.assertEqual(caught.exception.code, "council_rows_exist")
            self.assertEqual(rows_of(conn2), before)
            for item in (conn, conn2, conn3):
                item.close()

    def test_a_kill_before_the_commit_leaves_no_rows(self):
        from ledger import Ledger
        import interfaces

        class Killer:
            def __init__(self, inner):
                self.inner = inner
                self.calls = 0

            def unit(self, conn):
                return self.inner.unit(conn)

            def record_plan_round(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("simulated kill")
                return self.inner.record_plan_round(*args, **kwargs)

        with tempfile.TemporaryDirectory(prefix="council-kill-") as scratch:
            db = str(Path(scratch) / "control.db")
            led, conn = seed_plan(db, B)
            real = Ledger(conn=conn)
            writer = council._Rows(Killer(real), conn, "plan-1")
            with self.assertRaises(RuntimeError):
                council.run_case(load(ROUND_CAP), opener(ROUND_CAP),
                                 rows=writer)
            self.assertEqual(rows_of(conn), [])
            writer2 = council._Rows(real, conn, "plan-1")
            council.run_case(load(ROUND_CAP), opener(ROUND_CAP), rows=writer2)
            self.assertEqual(len(rows_of(conn)), 3)
            conn.close()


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
