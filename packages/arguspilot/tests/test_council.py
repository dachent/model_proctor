"""COU-2: blind packets, bound verdicts, reviewer failures, families, rows."""
import json
import unittest

from _support import run_module, import_package

import_package()
import council  # noqa: E402

A = "a" * 64
B = "b" * 64


def spec(i, family=None, chain=None):
    model = "model-%d" % i
    return {"id": "r%d" % i, "family": family or ("family-%d" % i),
            "model": model, "route": "primary", "chain": chain or [model]}


def reply(rid, sha=A, verdict="PASS", findings=None, contradiction="cx-1",
          model=None, route="primary"):
    return {"type": "review", "review": {
        "reviewer_id": rid, "artifact_sha256": sha, "verdict": verdict,
        "findings": findings or [], "contradiction": contradiction,
        "model": model or ("model-%s" % rid[1:]), "route": route}}


def finding(fid, klass="tests", severity="blocker"):
    return {"id": fid, "class": klass, "severity": severity,
            "claim": {"kind": "root_cause", "text": "a defect",
                      "falsifier": "run the seed and show it red"}}


def case(tier="T2", kind="plan", rounds=None, final=A, pool=None,
         chair=True, extra=None, author_family="family-a"):
    need = council.REVIEWERS[tier]
    pool = pool or [spec(i + 1, family="family-%s" % chr(98 + i))
                    for i in range(need)]
    document = {
        "schema": "bvh.council.case/1", "case_id": "unit-%s" % tier,
        "synthesized": True,
        "artifact": {"kind": kind, "tier": tier, "sha256": A},
        "author": {"id": "author-1", "family": author_family},
        "reviewers": pool,
        "chair": {"id": "chair-1", "family": "family-z",
                  "model": "model-chair", "route": "primary",
                  "chain": ["model-chair"]} if chair else None,
        "contradiction": {"id": "cx-1", "statement": "invented contradiction"},
        "packet_text": "invented packet text",
        "rounds": rounds or [],
        "final_artifact_sha256": final,
    }
    if chair:
        document["chair_reply"] = reply("chair-1", sha=final,
                                        model="model-chair")
        document["chair_summary"] = {"summary": "invented summary",
                                     "dissent": []}
    if extra:
        document["extra_reply"] = extra
    return document


def opener_for(document):
    replies = {}
    for index, round_doc in enumerate(document["rounds"]):
        for rid, item in round_doc["replies"].items():
            replies[("review", index + 1, rid)] = [item]
    chair = document.get("chair")
    if chair and document.get("chair_reply"):
        replies[("chair", 0, chair["id"])] = [document["chair_reply"]]
    if document.get("extra_reply"):
        replies[("extra", len(document["rounds"]),
                 document["reviewers"][0]["id"])] = [document["extra_reply"]]
    return council.RecordedOpener(replies)


def one_round(document):
    document["rounds"] = [{"artifact_sha256": A, "replies": {
        rid: reply(rid) for rid in (s["id"] for s in document["reviewers"])}}]
    return document


class Packet(unittest.TestCase):
    def test_the_packet_carries_one_seeded_contradiction_and_no_author(self):
        document = one_round(case("T3"))
        packet = council.build_packet(document, "r1", 1, A)
        text = json.dumps(packet)
        self.assertEqual(packet["contradiction"]["id"], "cx-1")
        self.assertNotIn("author-1", text)
        self.assertNotIn("model-author", text)
        self.assertNotIn('"r2"', text)
        self.assertNotIn('"r3"', text)
        self.assertEqual(packet["artifact"]["sha256"], A)


class Verdict(unittest.TestCase):
    def _packet(self):
        return council.build_packet(one_round(case("T2")), "r1", 1, A)

    def _spec(self):
        return spec(1, family="family-b")

    def test_a_verdict_without_the_artifact_hash_is_void(self):
        body = reply("r1")
        del body["review"]["artifact_sha256"]
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._packet(), body["review"], self._spec())
        self.assertEqual(caught.exception.code, "council_verdict_refused")

    def test_a_verdict_that_misses_the_seeded_contradiction_is_void(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._packet(),
                                reply("r1", contradiction="cx-9")["review"],
                                self._spec())
        self.assertEqual(caught.exception.code,
                         "council_contradiction_missing")

    def test_a_verdict_for_another_hash_is_void(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._packet(), reply("r1", sha=B)["review"],
                                self._spec())
        self.assertEqual(caught.exception.code,
                         "council_verdict_hash_mismatch")

    def test_an_off_chain_review_is_void(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._packet(), reply("r1")["review"],
                                {"id": "r1", "family": "family-b",
                                 "model": "model-1", "route": "primary",
                                 "chain": ["another-model"]})
        self.assertEqual(caught.exception.code, "council_off_chain")


class Failure(unittest.TestCase):
    def test_a_timeout_or_malformed_reply_is_a_reviewer_failure(self):
        document = case("T2")
        document["rounds"] = [{"artifact_sha256": A, "replies": {
            "r1": {"type": "timeout"},
            "r2": {"type": "malformed", "body": "not json"}}}]
        record = council.run_case(document, opener_for(document))
        round_record = record["rounds"][0]
        self.assertEqual(round_record["verdicts"], [])
        self.assertEqual(len(round_record["failures"]), 2)
        codes = sorted(item["code"] for item in round_record["failures"])
        self.assertEqual(codes, ["council_provider_failed",
                                 "council_reply_malformed"])
        self.assertEqual(record["verdict"], "VOID")
        self.assertFalse(record["holds_approval"])

    def test_a_foreign_field_in_a_reply_is_a_failure_not_a_verdict(self):
        document = case("T2")
        body = reply("r1")["review"]
        body["surprise"] = True
        document["rounds"] = [{"artifact_sha256": A, "replies": {
            "r1": {"type": "review", "review": body},
            "r2": reply("r2")}}]
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["rounds"][0]["verdicts"][0]["reviewer_id"], "r2")
        self.assertEqual(len(record["rounds"][0]["failures"]), 1)


class Families(unittest.TestCase):
    def test_two_fallbacks_to_one_family_count_as_one(self):
        pool = [spec(1, family="family-a"), spec(2, family="family-a"),
                spec(3, family="family-a")]
        document = case("T3", pool=pool)
        document["rounds"] = [
            {"artifact_sha256": A, "replies": {
                "r1": reply("r1"), "r2": reply("r2"), "r3": reply("r3")}},
            {"artifact_sha256": A, "replies": {
                "r1": reply("r1"), "r2": reply("r2"), "r3": reply("r3")}},
        ]
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["rounds"][0]["families"], ["family-a"])
        self.assertFalse(record["rounds"][0]["clean"])
        self.assertEqual(record["verdict"], "NOT CONVERGED")


class Author(unittest.TestCase):
    def test_an_author_in_the_pool_is_refused(self):
        document = case("T2")
        document["reviewers"][0]["id"] = "author-1"
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_author_reviewer")

    def test_a_t1_disproof_comes_from_another_family(self):
        document = case("T1", author_family="family-a",
                        pool=[spec(1, family="family-a")])
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_author_reviewer")


class Rows(unittest.TestCase):
    def test_an_agent_write_of_a_verdict_row_is_denied(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.record_round("agent", None, None, "plan-1", 1, A, "PASS", 2)
        self.assertEqual(caught.exception.code, "council_row_refused")


class Code(unittest.TestCase):
    def test_a_code_finding_holds_nothing_and_a_pass_never_approves(self):
        passed = one_round(case("T2", kind="code"))
        record = council.run_case(passed, opener_for(passed))
        self.assertEqual(record["verdict"], "PASS")
        self.assertFalse(record["holds_approval"])
        self.assertEqual(record["approval_effect"], "none")
        blocked = case("T2", kind="code")
        blocked["rounds"] = [{"artifact_sha256": A, "replies": {
            "r1": reply("r1", verdict="FAIL", findings=[finding("f-1")]),
            "r2": reply("r2")}}]
        record = council.run_case(blocked, opener_for(blocked))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertFalse(record["holds_approval"])
        self.assertEqual(record["open_findings"][0]["id"], "f-1")


class Entry(unittest.TestCase):
    def test_the_shipped_fuzz_checks_the_rules_after_every_step(self):
        run = run_module("council.py", "fuzz", "--seed", "3", "--count", "25")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertTrue(answer["ok"])
        self.assertGreaterEqual(answer["steps"], 25)


if __name__ == "__main__":
    unittest.main()
