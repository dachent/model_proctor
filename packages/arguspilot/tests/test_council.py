"""COU-2: text-bound packets, planted lines, bound verdicts, failures, families,
the chair, rows and the review's refusals."""
import json
import unittest

from _support import import_package, run_module

import_package()
import council  # noqa: E402

LINES = ["Invented line one.", "Invented line two.", "Invented line three."]
REVISED = ["Invented line one.", "Invented line two, revised.",
           "Invented line three."]
A = council.hash_text(LINES)
B = council.hash_text(REVISED)
ANSWER = (2, 4)


def leg(model, family):
    return {"model": model, "family": family}


def spec(i, family=None, legs=None):
    model = "model-%d" % i
    return {"id": "r%d" % i, "model": model, "route": "primary",
            "chain": legs or [leg(model, family or ("family-%s" % chr(98 + i)))]}


def reply(rid, sha=A, verdict="PASS", findings=None, lines=ANSWER, model=None,
          route="primary", **extra):
    body = {"reviewer_id": rid, "artifact_sha256": sha, "verdict": verdict,
            "findings": findings or [], "contradiction_lines": list(lines),
            "model": model or ("model-%s" % rid[1:]), "route": route}
    body.update(extra)
    return {"type": "review", "review": body}


def finding(fid, klass="tests", severity="blocker",
            falsifier="run the seed and show it red"):
    claim = {"kind": "root_cause", "text": "a defect " + fid}
    if falsifier:
        claim["falsifier"] = falsifier
    return {"id": fid, "class": klass, "severity": severity, "claim": claim}


def round_doc(lines=None, replies=None, sha=None):
    lines = list(lines or LINES)
    return {"text_lines": lines,
            "artifact_sha256": sha or council.hash_text(lines),
            "replies": replies or {}}


def case(tier="T2", kind="plan", rounds=None, final_lines=None, pool=None,
         chair=True, extra=None, author_family="family-a", chair_reply=None,
         text_lines=None, seed=0):
    need = council.REVIEWERS[tier]
    pool = pool or [spec(i + 1, family="family-%s" % chr(98 + i))
                    for i in range(need)]
    first = list(text_lines or LINES)
    document = {
        "schema": "bvh.council.case/1", "case_id": "unit-%s" % tier,
        "synthesized": True, "seed": seed,
        "artifact": {"kind": kind, "tier": tier,
                     "sha256": council.hash_text(first)},
        "author": {"id": "author-1", "family": author_family},
        "reviewers": pool,
        "chair": {"id": "chair-1", "model": "model-chair", "route": "primary",
                  "chain": [leg("model-chair", "family-z")]} if chair else None,
        "text_lines": first,
        "contradiction": {"id": "cx-1", "line": 2,
                          "statement": "Invented planted line: both."},
        "rounds": rounds or [],
    }
    if final_lines is not None:
        document["final_text_lines"] = list(final_lines)
        document["final_artifact_sha256"] = council.hash_text(final_lines)
    if chair:
        document["chair_reply"] = chair_reply or {
            "summary": "invented summary", "dissent": [],
            "model": "model-chair", "route": "primary"}
    if extra:
        document["extra_reply"] = extra
    return document


def all_pass(lines=None, sha=None, models=None):
    lines = list(lines or LINES)
    sha = sha or council.hash_text(lines)
    replies = {}
    for i in (1, 2, 3):
        model = (models or {}).get("r%d" % i, "model-%d" % i)
        replies["r%d" % i] = reply("r%d" % i, sha=sha, lines=ANSWER,
                                   model=model)
    return round_doc(lines, replies, sha)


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


class Text(unittest.TestCase):
    def test_the_text_is_bound_to_its_hash(self):
        document = case("T2")
        document["artifact"]["sha256"] = B
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_case_refused")
        bad = round_doc(replies={})
        bad["artifact_sha256"] = B
        document = case("T2", rounds=[bad])
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_case_refused")

    def test_each_round_has_its_own_text(self):
        document = case("T3", rounds=[
            round_doc(LINES, {"r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
                              "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(REVISED, {"r1": reply("r1", sha=B),
                                "r2": reply("r2", sha=B),
                                "r3": reply("r3", sha=B)})])
        processed = council._case(document)
        self.assertNotEqual(processed["rounds"][0]["sha256"],
                            processed["rounds"][1]["sha256"])


class Packet(unittest.TestCase):
    def test_the_packet_plants_the_lines_and_carries_no_answer(self):
        document = council._case(case("T3"))
        packet = council.build_packet(document, "r1", 1, document["first"])
        text = json.dumps(packet)
        self.assertEqual(len(packet["lines"]), 4)
        self.assertEqual(packet["artifact"]["sha256"], A)
        self.assertNotIn("cx-1", text)
        self.assertNotIn("author-1", text)
        self.assertNotIn("family-a", text)
        self.assertNotIn("contradiction_lines", text)
        self.assertNotIn("expected", text)
        self.assertNotIn("[2, 4]", text)

    def test_no_request_carries_the_answer_or_the_id(self):
        document = case("T2", rounds=[all_pass()])
        transport = opener_for(document)
        council.run_case(document, transport)
        for request in transport.requests:
            body = json.dumps(request["body"]) + json.dumps(request["headers"])
            self.assertNotIn("cx-1", body)
            self.assertNotIn("expected", body)
            self.assertNotIn("contradiction_lines", body)

    def test_a_reply_that_echoes_the_packet_is_void(self):
        document = case("T2", rounds=[round_doc(replies={
            "r1": reply("r1", lines=[1, 2, 3, 4]), "r2": reply("r2")})])
        record = council.run_case(document, opener_for(document))
        self.assertEqual([item["code"] for item in record["rounds"][0]["void"]],
                         ["council_contradiction_echo"])


class Verdict(unittest.TestCase):
    def _case(self):
        document = case("T2", rounds=[all_pass()])
        return council._case(document)

    def test_a_verdict_without_the_artifact_hash_is_void(self):
        body = reply("r1")["review"]
        del body["artifact_sha256"]
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._case(), body, "r1")
        self.assertEqual(caught.exception.code, "council_verdict_refused")

    def test_wrong_or_missing_lines_are_void(self):
        for lines in ([1, 3], [2], []):
            with self.assertRaises(council.CouncilRefused) as caught:
                council.check_reply(self._case(),
                                    reply("r1", lines=lines)["review"], "r1")
            self.assertEqual(caught.exception.code,
                             "council_contradiction_missing", lines)

    def test_a_verdict_for_another_hash_is_void(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._case(),
                                reply("r1", sha=B)["review"], "r1")
        self.assertEqual(caught.exception.code,
                         "council_verdict_hash_mismatch")

    def test_an_off_chain_review_is_void(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.check_reply(self._case(),
                                reply("r1", model="another-model")["review"],
                                "r1")
        self.assertEqual(caught.exception.code, "council_off_chain")

    def test_check_needs_a_reviewer(self):
        run = run_module("council.py", "check", "--case", "a.json",
                         "--reply", "b.json")
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("Traceback", run.stderr + run.stdout)


class Failure(unittest.TestCase):
    def test_a_timeout_or_malformed_reply_is_a_reviewer_failure(self):
        document = case("T2", rounds=[round_doc(replies={
            "r1": {"type": "timeout"},
            "r2": {"type": "malformed", "body": "not json"}})])
        record = council.run_case(document, opener_for(document))
        round_record = record["rounds"][0]
        self.assertEqual(round_record["verdicts"], [])
        self.assertEqual(sorted(item["code"] for item in round_record["failures"]),
                         ["council_provider_failed", "council_reply_malformed"])
        self.assertEqual(record["verdict"], "VOID")

    def test_a_foreign_field_is_a_failure_not_a_verdict(self):
        body = reply("r1")["review"]
        body["surprise"] = True
        document = case("T2", rounds=[round_doc(replies={
            "r1": {"type": "review", "review": body}, "r2": reply("r2")})])
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["rounds"][0]["verdicts"][0]["reviewer_id"], "r2")
        self.assertEqual(len(record["rounds"][0]["failures"]), 1)


class Families(unittest.TestCase):
    def test_three_fallbacks_to_one_model_are_one_family(self):
        shared = leg("model-shared", "family-a")
        pool = [spec(1, legs=[leg("model-1", "family-a"), shared]),
                spec(2, legs=[leg("model-2", "family-b"), shared]),
                spec(3, legs=[leg("model-3", "family-c"), shared])]
        answers = {"r1": "model-shared", "r2": "model-shared",
                   "r3": "model-shared"}
        document = case("T3", pool=pool, rounds=[
            all_pass(models=answers), all_pass(models=answers)])
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["rounds"][0]["families"], ["family-a"])
        self.assertFalse(record["rounds"][0]["clean"])
        self.assertEqual(record["verdict"], "NOT CONVERGED")

    def test_a_pool_that_cannot_reach_the_minimum_is_refused_before_a_call(self):
        document = case("T3", pool=[spec(1, family="family-a"),
                                    spec(2, family="family-a"),
                                    spec(3, family="family-a")],
                        rounds=[all_pass()])
        transport = opener_for(document)
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, transport)
        self.assertEqual(caught.exception.code, "council_pool_refused")
        self.assertEqual(transport.calls, [])


class Findings(unittest.TestCase):
    def test_two_reviewers_may_use_the_same_finding_id(self):
        document = case("T2", rounds=[round_doc(replies={
            "r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
            "r2": reply("r2", verdict="FAIL", findings=[finding("f1")])})])
        record = council.run_case(document, opener_for(document))
        self.assertEqual(len(record["open_findings"]), 2)

    def test_one_bad_finding_keeps_the_good_ones_and_the_verdict(self):
        document = case("T2", rounds=[round_doc(replies={
            "r1": reply("r1", verdict="FAIL", findings=[finding("good"),
                                       finding("bad", falsifier=None)]),
            "r2": reply("r2")})])
        record = council.run_case(document, opener_for(document))
        verdict = record["rounds"][0]["verdicts"][0]
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertEqual([item["id"] for item in verdict["findings"]], ["good"])
        self.assertEqual(verdict["refused_findings"][0]["code"],
                         "claim_falsifier_missing")
        self.assertIn("good", [item["id"] for item in record["open_findings"]])


class BlockerClass(unittest.TestCase):
    def test_a_shared_class_is_enough(self):
        document = case("T3", rounds=[
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f1", "a"),
                                                         finding("f2", "b")]),
                               "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f3", "a")]),
                               "r2": reply("r2"), "r3": reply("r3")})])
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["action"], "REDESIGN")


class Chair(unittest.TestCase):
    def test_the_chair_gets_the_findings_and_stable_labels(self):
        document = case("T3", rounds=[
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
                               "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f2")]),
                               "r2": reply("r2"), "r3": reply("r3")})])
        record = council.run_case(document, opener_for(document))
        packet = council.chair_packet(record["rounds"], None, A)
        text = json.dumps(packet)
        self.assertIn("f1", text)
        self.assertIn("reviewer-1", text)
        first = {item["reviewer"] for item in packet["rounds"][0]["verdicts"]}
        second = {item["reviewer"] for item in packet["rounds"][1]["verdicts"]}
        self.assertEqual(first, second)

    def test_a_dissent_naming_no_finding_is_a_chair_failure(self):
        document = case("T2", rounds=[all_pass()],
                        chair_reply={"summary": "invented",
                                     "model": "model-chair", "route": "primary",
                                     "dissent": [{"finding_id": "no-such"}]})
        record = council.run_case(document, opener_for(document))
        self.assertFalse(record["converged"])
        self.assertEqual(record["chair"]["failure"]["code"],
                         "council_chair_dissent")

    def test_a_dissent_on_a_duplicated_id_names_its_round(self):
        rounds = [
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
                               "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
                               "r2": reply("r2"), "r3": reply("r3")})]
        for dissent, ok in (([{"finding_id": "f1"}], False),
                            ([{"finding_id": "f1", "round": 1}], True),
                            ([{"finding_id": "f1", "round": 2}], True)):
            document = case("T3", rounds=rounds,
                            chair_reply={"summary": "invented",
                                         "model": "model-chair",
                                         "route": "primary",
                                         "dissent": dissent})
            record = council.run_case(document, opener_for(document))
            self.assertEqual(record["converged"], False)
            self.assertEqual(record["chair"].get("failure") is None, ok, dissent)

    def test_a_dissent_on_the_extra_read_is_allowed(self):
        document = case("T3", rounds=[
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
                               "r2": reply("r2"), "r3": reply("r3")}),
            round_doc(replies={"r1": reply("r1", verdict="FAIL", findings=[finding("f2")]),
                               "r2": reply("r2"), "r3": reply("r3")})],
            final_lines=REVISED,
            extra=reply("r1", sha=B, verdict="FAIL", findings=[finding("f3")]),
            chair_reply={"summary": "invented", "model": "model-chair",
                         "route": "primary",
                         "dissent": [{"finding_id": "f3", "round": "extra"}]})
        record = council.run_case(document, opener_for(document))
        self.assertIsNone(record["chair"].get("failure"))

    def test_a_chair_timeout_is_not_a_pass(self):
        document = case("T2", rounds=[all_pass()])
        document.pop("chair_reply")
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["verdict"], "NOT CONVERGED")
        self.assertIn("failure", record["chair"])


class Author(unittest.TestCase):
    def test_an_author_in_the_pool_is_refused(self):
        document = case("T3", rounds=[all_pass()])
        document["reviewers"][0]["id"] = "author-1"
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_author_reviewer")


class Incomplete(unittest.TestCase):
    def test_a_t3_case_with_one_failed_round_is_incomplete(self):
        document = case("T3", rounds=[round_doc(replies={
            "r1": reply("r1", verdict="FAIL", findings=[finding("f1")]),
            "r2": reply("r2"), "r3": reply("r3")})])
        with self.assertRaises(council.CouncilRefused) as caught:
            council.run_case(document, opener_for(document))
        self.assertEqual(caught.exception.code, "council_case_incomplete")


class Rows(unittest.TestCase):
    def test_an_agent_write_of_a_verdict_row_is_denied(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.record_round("agent", None, None, "plan-1", 1, A, "PASS", 2)
        self.assertEqual(caught.exception.code, "council_row_refused")


class Code(unittest.TestCase):
    def test_a_code_pass_never_approves(self):
        document = case("T2", kind="code", rounds=[all_pass()])
        record = council.run_case(document, opener_for(document))
        self.assertEqual(record["verdict"], "PASS")
        self.assertFalse(record["holds_approval"])
        self.assertEqual(record["approval_effect"], "none")


class Entry(unittest.TestCase):
    def test_the_shipped_fuzz_checks_the_rules_after_every_step(self):
        run = run_module("council.py", "fuzz", "--seed", "3", "--count", "25")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertTrue(answer["ok"], answer)
        self.assertGreaterEqual(answer["steps"], 25)


if __name__ == "__main__":
    unittest.main()
