"""The model test: a small model of who answered with which model, what was
read and what the chair said; verdict, rows and plan_digest compared after every
scene against the real Ledger."""
import json
import tempfile
import unittest
from pathlib import Path

from _support import import_package

import_package()
import council  # noqa: E402

CORPUS = Path(__file__).resolve().parents[1] / "replay_corpus" / "council"
CLEAN_DOC = json.loads((CORPUS / "clean-round.json").read_text(encoding="utf-8"))
CAP_DOC = json.loads((CORPUS / "round-cap.json").read_text(encoding="utf-8"))
TEXT_A = CLEAN_DOC["text_lines"]
TEXT_B = CAP_DOC["final_text_lines"]
A = CLEAN_DOC["artifact"]["sha256"]
B = council.hash_text(TEXT_B)
ANSWER = [2, 4]


def leg(model, family):
    return {"model": model, "family": family}


def spec(i, family):
    model = "model-%d" % i
    return {"id": "r%d" % i, "model": model, "route": "primary",
            "chain": [leg(model, family)]}


def reply(rid, sha=A, verdict="PASS", findings=None, model=None):
    return {"type": "review", "review": {
        "reviewer_id": rid, "artifact_sha256": sha, "verdict": verdict,
        "findings": findings or [], "contradiction_lines": list(ANSWER),
        "model": model or ("model-%s" % rid[1:]), "route": "primary"}}


def finding(fid, klass="tests", falsifier="run the seed and show it red"):
    claim = {"kind": "root_cause", "text": "a defect " + fid}
    if falsifier:
        claim["falsifier"] = falsifier
    return {"id": fid, "class": klass, "severity": "blocker", "claim": claim}


def round_doc(lines=None, replies=None):
    lines = list(lines or TEXT_A)
    return {"text_lines": lines, "artifact_sha256": council.hash_text(lines),
            "replies": replies or {}}


def case(tier, pool, rounds, final_lines=None, chair_reply=True, extra=None):
    document = {"schema": "bvh.council.case/1", "case_id": "model",
                "synthesized": True, "seed": 0,
                "artifact": {"kind": "plan", "tier": tier, "sha256": A},
                "author": {"id": "author-1", "family": "family-a"},
                "reviewers": pool,
                "chair": {"id": "chair-1", "model": "model-chair",
                          "route": "primary",
                          "chain": [leg("model-chair", "family-z")]}
                if tier != "T1" else None,
                "text_lines": list(TEXT_A),
                "contradiction": {"id": "cx-1", "line": 2,
                                  "statement": "Invented planted line."},
                "rounds": rounds}
    if final_lines is not None:
        document["final_text_lines"] = list(final_lines)
        document["final_artifact_sha256"] = council.hash_text(final_lines)
    if chair_reply and tier != "T1":
        document["chair_reply"] = {"summary": "invented summary",
                                   "dissent": [], "model": "model-chair",
                                   "route": "primary"}
    if extra:
        document["extra_reply"] = extra
    return document


def opener_for(document):
    replies = {}
    for index, round_doc_ in enumerate(document["rounds"]):
        for rid, item in round_doc_["replies"].items():
            replies[("review", index + 1, rid)] = [item]
    chair = document.get("chair")
    if chair and document.get("chair_reply"):
        replies[("chair", 0, chair["id"])] = [
            {"type": "chair", "reply": document["chair_reply"]}]
    if document.get("extra_reply"):
        replies[("extra", len(document["rounds"]),
                 document["reviewers"][0]["id"])] = [document["extra_reply"]]
    return council.RecordedOpener(replies)


def hashes_of(document):
    values = [council.hash_text(item["text_lines"])
              for item in document["rounds"]]
    if document.get("final_text_lines"):
        values.append(council.hash_text(document["final_text_lines"]))
    elif values:
        values.append(values[-1])
    return values


def seed_plans(db_path, hashes):
    from ledger import Ledger
    led = Ledger.create(db_path)
    conn = led.connection()
    led.create_mission(conn, "m", "mission")
    led.create_ticket(conn, "T-1", "ticket", mission_id="m")
    for sha in sorted(set(hashes)):
        led.record_plan(conn, "plan-" + sha[:8], "T-1", "locator", sha,
                        state="VERIFIED")
    return led, conn


def rows_of(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT round_no, artifact_hash, verdict, reviewer_count "
        "FROM plan_rounds ORDER BY rowid")]


def run_scene(document, transport, only=None):
    with tempfile.TemporaryDirectory(prefix="council-model-") as scratch:
        db = str(Path(scratch) / "control.db")
        hashes = hashes_of(document) if only is None else only
        led, conn = seed_plans(db, hashes)
        ledger, conn2, writer = council._open_rows(db, "T-1")
        record = council.run_case(document, transport, rows=writer)
        rows = rows_of(conn2)
        answer = led.plan_digest(conn, "T-1")
        conn.close()
        conn2.close()
        return record, rows, answer


class Scenes(unittest.TestCase):
    def test_a_fallback_to_one_model_is_one_family(self):
        shared = leg("model-shared", "family-a")
        pool = [dict(spec(1, "family-a"), chain=[leg("model-1", "family-a"), shared]),
                dict(spec(2, "family-b"), chain=[leg("model-2", "family-b"), shared]),
                dict(spec(3, "family-c"), chain=[leg("model-3", "family-c"), shared])]
        answers = {"r1": "model-shared", "r2": "model-shared",
                   "r3": "model-shared"}
        rounds = [round_doc(replies={
            rid: reply(rid, model=answers[rid]) for rid in ("r1", "r2", "r3")})
            for _ in range(2)]
        document = case("T3", pool, rounds)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(record["rounds"][0]["families"], ["family-a"])
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertEqual([row[2] for row in rows],
                         ["FAIL", "FAIL", "NOT CONVERGED"])
        self.assertIsNone(answer)

    def test_a_chair_timeout_is_not_a_pass(self):
        pool = [spec(1, "family-b"), spec(2, "family-c"), spec(3, "family-a")]
        rounds = [round_doc(replies={
            rid: reply(rid) for rid in ("r1", "r2", "r3")})]
        document = case("T3", pool, rounds, chair_reply=False)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertIn("failure", record["chair"])
        self.assertEqual([row[2] for row in rows], ["NOT CONVERGED"])
        self.assertIsNone(answer)

    def test_a_changed_hash_after_a_clean_round_is_never_a_pass(self):
        pool = [spec(1, "family-b"), spec(2, "family-c"), spec(3, "family-a")]
        rounds = [round_doc(replies={
            rid: reply(rid) for rid in ("r1", "r2", "r3")})]
        document = case("T3", pool, rounds, final_lines=TEXT_B,
                        extra=reply("r1", sha=B))
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertEqual(record["extra_read"]["artifact_sha256"], B)
        self.assertEqual([row[2] for row in rows], ["NOT CONVERGED"])
        self.assertEqual(rows[0][1], B)
        self.assertFalse(any(row[1] == A for row in rows))
        self.assertIsNone(answer)

    def test_equal_finding_ids_are_each_open(self):
        pool = [spec(1, "family-b"), spec(2, "family-c")]
        rounds = [round_doc(replies={
            "r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
            "r2": reply("r2", verdict="FAIL", findings=[finding("f1")])})]
        document = case("T2", pool, rounds)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(len(record["open_findings"]), 2)
        self.assertEqual([row[2] for row in rows], ["FAIL", "NOT CONVERGED"])
        self.assertIsNone(answer)

    def test_one_bad_finding_among_good_keeps_the_good(self):
        pool = [spec(1, "family-b"), spec(2, "family-c")]
        rounds = [round_doc(replies={
            "r1": reply("r1", verdict="FAIL",
                        findings=[finding("good"), finding("bad", falsifier=None)]),
            "r2": reply("r2")})]
        document = case("T2", pool, rounds)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual([f["id"] for f in record["open_findings"]], ["good"])
        self.assertEqual(record["rounds"][0]["verdicts"][0]["refused_findings"][0]["code"],
                         "claim_falsifier_missing")
        self.assertIsNone(answer)

    def test_a_clean_pass_writes_one_pass_row(self):
        pool = [spec(1, "family-b"), spec(2, "family-c"), spec(3, "family-a")]
        rounds = [round_doc(replies={
            rid: reply(rid) for rid in ("r1", "r2", "r3")})]
        document = case("T3", pool, rounds)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(record["verdict"], "PASS")
        self.assertEqual([row[2] for row in rows], ["PASS"])
        self.assertEqual(answer, A)

    def test_two_rounds_sharing_a_blocker_class(self):
        pool = [spec(1, "family-b"), spec(2, "family-c"), spec(3, "family-a")]
        rounds = [
            round_doc(replies={"r1": reply("r1", verdict="FAIL",
                                           findings=[finding("f1", "a"),
                                                     finding("f2", "b")]),
                               "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(replies={"r1": reply("r1", verdict="FAIL",
                                           findings=[finding("f3", "a")]),
                               "r2": reply("r2"), "r3": reply("r3")})]
        document = case("T3", pool, rounds)
        record, rows, answer = run_scene(document, opener_for(document))
        self.assertEqual(record["action"], "REDESIGN")
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertIsNone(answer)


if __name__ == "__main__":
    unittest.main()
