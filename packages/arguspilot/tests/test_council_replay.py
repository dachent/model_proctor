"""COU-2 on recorded outputs: the cap, the one extra read, the clean round and
the chair. The round-cap case is SYNTHESIZED with invented text because the
S-FX corpus records no such case (docs/steps/S-FX.md:85)."""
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


def seed_plan(db_path, digest=A):
    from ledger import Ledger
    led = Ledger.create(db_path)
    conn = led.connection()
    led.create_mission(conn, "mission-1", "an invented mission")
    led.create_ticket(conn, "T-1", "an invented ticket", mission_id="mission-1")
    led.record_plan(conn, "plan-1", "T-1", "invented:notes:1", digest)
    return conn


def rows_of(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT round_no, artifact_hash, verdict, reviewer_count "
        "FROM plan_rounds ORDER BY round_no")]


class Cap(unittest.TestCase):
    def test_the_replay_stops_at_the_cap_with_summary_and_dissent(self):
        document = load(ROUND_CAP)
        transport = opener(ROUND_CAP)
        record = council.run_case(document, transport)
        self.assertEqual(record["rounds_run"], 2)
        self.assertEqual(record["calls"], 8)
        self.assertEqual(record["calls"], len(transport.calls))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertFalse(record["converged"])
        self.assertEqual(record["action"], "REDESIGN")
        self.assertTrue(record["chair"]["summary"])
        self.assertTrue(record["chair"]["dissent"])
        self.assertFalse(record["holds_approval"])
        self.assertIn("f-1", [f["id"] for f in record["open_findings"]])
        self.assertIn("f-2", [f["id"] for f in record["open_findings"]])

    def test_one_extra_read_of_an_unread_change_then_not_converged(self):
        document = load(ROUND_CAP)
        transport = opener(ROUND_CAP)
        record = council.run_case(document, transport)
        self.assertIsNotNone(record["extra_read"])
        self.assertEqual(record["extra_read"]["artifact_sha256"], B)
        self.assertEqual(record["extra_read"]["reviewer_id"], "r1")
        self.assertEqual(record["extra_read"]["kind"], "verdict")
        self.assertIn("f-3", [f["id"] for f in record["open_findings"]])
        # no round follows the extra read: every call after it is the chair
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
        self.assertEqual(sum(1 for call in transport.calls if call[0] == "review"), 6)
        self.assertEqual(sum(1 for call in transport.calls if call[0] == "extra"), 1)
        self.assertEqual(sum(1 for call in transport.calls if call[0] == "chair"), 1)
        self.assertEqual(record["calls"], len(transport.calls))


class Clean(unittest.TestCase):
    def test_a_clean_round_ends_the_loop(self):
        document = load(CLEAN)
        transport = opener(CLEAN)
        record = council.run_case(document, transport)
        self.assertEqual(record["rounds_run"], 1)
        self.assertEqual(record["calls"], 4)
        self.assertEqual(record["calls"], len(transport.calls))
        self.assertEqual(record["verdict"], "PASS")
        self.assertTrue(record["converged"])
        self.assertIsNone(record["extra_read"])
        self.assertEqual(record["action"], "NONE")
        self.assertFalse(record["open_findings"])


class SameBlocker(unittest.TestCase):
    def test_two_rounds_of_one_blocker_class_ask_for_redesign_or_advice(self):
        plan = dict(load(ROUND_CAP))
        record = council.run_case(plan, opener(ROUND_CAP))
        self.assertEqual(record["action"], "REDESIGN")
        code = dict(load(ROUND_CAP))
        code["artifact"] = dict(code["artifact"], kind="code")
        record = council.run_case(code, opener(ROUND_CAP))
        self.assertEqual(record["action"], "ADVICE")
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertFalse(record["holds_approval"])


class Rows(unittest.TestCase):
    def test_the_runner_writes_the_plan_rounds_through_the_shipped_entry_point(self):
        with tempfile.TemporaryDirectory(prefix="council-rows-") as scratch:
            db = str(Path(scratch) / "control.db")
            conn = seed_plan(db)
            ledger, conn2, writer = council._open_rows(db, "plan-1")
            record = council.run_case(load(ROUND_CAP), opener(ROUND_CAP),
                                      rows=writer)
            self.assertEqual(record["verdict"], "NOT CONVERGED")
            rows = rows_of(conn)
            self.assertEqual([row[0] for row in rows], [1, 2, 3])
            self.assertEqual([row[2] for row in rows],
                             ["FAIL", "FAIL", "NOT CONVERGED"])
            self.assertEqual(rows[-1][1], B)
            self.assertEqual(rows[-1][3], 6)
            conn.close()
            conn2.close()

    def test_the_replay_entry_point_with_a_store_writes_the_rows(self):
        with tempfile.TemporaryDirectory(prefix="council-cli-") as scratch:
            db = str(Path(scratch) / "control.db")
            conn = seed_plan(db)
            run = run_module("council.py", "replay", "--case", str(ROUND_CAP),
                             "--db", db, "--plan-id", "plan-1")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            answer = json.loads(run.stdout)
            self.assertEqual(answer["verdict"], "NOT CONVERGED")
            rows = rows_of(conn)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[-1][2], "NOT CONVERGED")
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


if __name__ == "__main__":
    unittest.main()
