#!/usr/bin/env python3
"""WIRE-F — `council.py run`: one live round per call, over a real ledger.

The council's replay path is unchanged; this file drives the live one with a
fake worker (`council_fake_worker.py`) started through `gov.worker.launch`, over
a control store with a plan written by `plan_home.drafted`. No network, no key,
no provider host. Ten cases: a PASS, findings then a PASS in round two, a
REDESIGN, the cap with its extra read, a void reviewer, a worker with no answer,
a secret in the draft, two families missing, a URL route refused, and replay
byte for byte.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "gov", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import council  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import state_schema  # noqa: E402

FAKE = str(_HERE / "council_fake_worker.py")
TICKET = "PROJ-1"
HOME = {"kind": "comment"}
DRAFT = ("The runner starts one lane.\n"
         "\n"
         "It reads the store once.\n"
         "Every step is a receipt.\n")


def chain(*pairs):
    return [{"model": model, "family": family} for model, family in pairs]


class Bed:
    """A control store, a plan, a work folder and a config with one worker."""

    def __init__(self, test, *, tier="T1", reviewers=None, chair=None,
                 text=DRAFT):
        self.test = test
        self.folder = tempfile.mkdtemp(prefix="wire-f-")
        test.addCleanup(shutil.rmtree, self.folder, True)
        self.db = os.path.join(self.folder, "control.db")
        self.work = os.path.join(self.folder, "work")
        self.run_dir = os.path.join(self.folder, "runs")
        os.makedirs(self.work, exist_ok=True)
        os.makedirs(self.run_dir, exist_ok=True)
        self.conn = state_schema.open_control(self.db, create=True)
        test.addCleanup(self.conn.close)
        state_schema.set_incidents_source(self.conn, "control.db")
        self.store = ledger_module.Ledger(conn=self.conn)
        self.tier = tier
        self.text = text
        self.reviewers = reviewers or [
            {"id": "r1", "model": "m1", "route": "worker",
             "chain": chain(("m1", "google")),
             "worker": self.worker()}]
        self.chair = chair
        for _one in self.reviewers + ([self.chair] if self.chair else []):
            _worker = _one.setdefault("worker", {})
            _worker.setdefault("delegate", FAKE)
            _worker["workspace"] = self.folder
            _worker["run_dir"] = self.run_dir
            _worker.setdefault("agent", "council-%s" % _one["id"])
        self.plan_id = self.plan(text)
        self.config_path = os.path.join(self.folder, "config.json")
        with open(self.config_path, "w", encoding="utf-8", newline="\n") as one:
            json.dump({"author": {"id": "a1", "family": "openai"},
                       "policy": {"scan": "secret-engine/v1",
                                  "fail_closed": True},
                       "reviewers": self.reviewers,
                       "chair": self.chair}, one)
        self.draft = os.path.join(self.folder, "draft.md")
        with open(self.draft, "w", encoding="utf-8", newline="\n") as one:
            one.write(self.body)

    def worker(self):
        return {"agent": "council-r1", "workspace": self.folder,
                "run_dir": self.run_dir, "delegate": FAKE}

    def plan(self, text):
        body = "the plan\n\n" + text
        self.body = body
        self.conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?,?,?,?,?)",
            (TICKET, "a ticket", "CODING", "2026-12-21T00:00:00",
             "2026-12-21T00:00:00"))
        self.conn.commit()
        plan_home.drafted(self.store, self.conn, TICKET, body, HOME, "")
        digest = plan_home.digest_of(body)
        # the council's text is the plan's body: its digest is the row's
        self.conn.execute(
            "INSERT OR REPLACE INTO plans(id, ticket_key, locator, digest, "
            "state, digest_source, created_at) VALUES(?,?,?,?,?,?,?)",
            ("plan-%s" % digest[:24], TICKET, "comment", digest, "DRAFT",
             "drafted", "2026-12-21T00:00:00"))
        self.conn.commit()
        return "plan-%s" % digest[:24]

    def mode(self, **body):
        with open(os.path.join(self.run_dir, "mode.json"), "w",
                  encoding="utf-8", newline="\n") as one:
            body.setdefault("model", self.reviewers[0]["model"])
            body.setdefault("models", {one["id"]: one["model"]
                                       for one in self.reviewers
                                       + ([self.chair] if self.chair else [])})
            json.dump(body, one)

    def redraft(self, text):
        self.text = text
        self.plan_id = self.plan(text)
        with open(self.draft, "w", encoding="utf-8", newline="\n") as one:
            one.write(self.body)

    def run(self, round_no, *, extra=False):
        return council.run(self.draft, TICKET, self.plan_id, self.tier,
                           self.db, round_no, self.work, self.config_path,
                           extra=extra)

    def rows(self):
        return [dict(one) for one in self.conn.execute(
            "SELECT round_no, artifact_hash, verdict FROM plan_rounds "
            "ORDER BY round_no")]


class Live(unittest.TestCase):

    def test_a_clean_round_is_a_pass_with_one_row_at_the_plans_digest(self):
        bed = Bed(self)
        bed.mode(mode="pass")
        record = bed.run(1)
        self.assertEqual(record["verdict"], "PASS", record)
        self.assertEqual(len(bed.rows()), 1, bed.rows())
        digest = plan_home.digest_of("the plan\n\n" + DRAFT)
        self.assertEqual(bed.rows()[0]["artifact_hash"], digest)
        self.assertEqual(bed.rows()[0]["round_no"], 1)

    def test_findings_then_a_pass_in_round_two(self):
        second = DRAFT + "It is measured twice.\n"
        bed = Bed(self, tier="T3",
                  reviewers=[
                      {"id": "r1", "model": "m1", "route": "worker",
                       "chain": chain(("m1", "google")),
                       "worker": {"agent": "council-r1",
                                  "workspace": "", "run_dir": "",
                                  "delegate": FAKE}},
                      {"id": "r2", "model": "m2", "route": "worker",
                       "chain": chain(("m2", "meta")),
                       "worker": {"agent": "council-r2",
                                  "workspace": "", "run_dir": "",
                                  "delegate": FAKE}},
                      {"id": "r3", "model": "m3", "route": "worker",
                       "chain": chain(("m3", "google")),
                       "worker": {"agent": "council-r3",
                                  "workspace": "", "run_dir": "",
                                  "delegate": FAKE}}],
                  chair={"id": "c1", "model": "m9", "route": "worker",
                         "chain": chain(("m9", "meta"), ("m1", "google")),
                         "worker": {"agent": "council-c1", "workspace": "",
                                    "run_dir": "", "delegate": FAKE}})
        for one in bed.reviewers + [bed.chair]:
            one["worker"].update(workspace=bed.folder, run_dir=bed.run_dir)
        bed.mode(mode="findings")
        first = bed.run(1)
        self.assertEqual(first["verdict"], "IN PROGRESS", first)
        self.assertEqual(len(bed.rows()), 1, bed.rows())
        bed.redraft(second)
        bed.mode(mode="pass")
        second_record = bed.run(2)
        self.assertEqual(second_record["verdict"], "PASS", second_record)
        self.assertEqual([one["round_no"] for one in bed.rows()], [1, 2])

    def test_a_repeated_blocker_class_is_a_redesign(self):
        second = DRAFT + "Another line.\n"
        bed = Bed(self, tier="T3", reviewers=[
            {"id": "r1", "model": "m1", "route": "worker",
             "chain": chain(("m1", "google")), "worker": {"agent": "r1",
                                                          "workspace": "",
                                                          "run_dir": "",
                                                          "delegate": FAKE}},
            {"id": "r2", "model": "m2", "route": "worker",
             "chain": chain(("m2", "meta")), "worker": {"agent": "r2",
                                                        "workspace": "",
                                                        "run_dir": "",
                                                        "delegate": FAKE}},
            {"id": "r3", "model": "m3", "route": "worker",
             "chain": chain(("m3", "google")), "worker": {"agent": "r3",
                                                          "workspace": "",
                                                          "run_dir": "",
                                                          "delegate": FAKE}}],
            chair={"id": "c1", "model": "m9", "route": "worker",
                   "chain": chain(("m9", "meta"), ("m1", "google")),
                   "worker": {"agent": "c1", "workspace": "", "run_dir": "",
                              "delegate": FAKE}})
        for one in bed.reviewers + [bed.chair]:
            one["worker"].update(workspace=bed.folder, run_dir=bed.run_dir)
        bed.mode(mode="redesign", class_="tests")
        bed.run(1)
        bed.redraft(second)
        bed.mode(mode="redesign", class_="tests")
        record = bed.run(2)
        self.assertEqual(record["action"], "REDESIGN", record)

    def test_at_the_cap_it_is_not_converged_and_the_extra_read_is_one_more(self):
        bed = Bed(self)
        bed.mode(mode="findings")
        record = bed.run(1)
        self.assertEqual(record["verdict"], "NOT CONVERGED", record)
        bed.redraft(DRAFT + "A changed line.\n")
        bed.mode(mode="pass")
        answer = bed.run(1, extra=True)
        self.assertEqual(answer["verdict"], "NOT CONVERGED", answer)
        self.assertIsNotNone(answer["extra_read"], answer)

    def test_a_reply_without_its_model_is_void(self):
        bed = Bed(self)
        bed.mode(mode="void")
        record = bed.run(1)
        self.assertEqual(record["verdict"], "VOID", record)

    def test_a_worker_that_writes_no_answer_is_refused(self):
        bed = Bed(self)
        bed.mode(mode="noanswer")
        with self.assertRaises(council.CouncilRefused) as caught:
            bed.run(1)
        self.assertEqual(caught.exception.code, council.COUNCIL_TRANSPORT_FAILED)

    def test_a_secret_in_the_draft_is_refused_before_any_call(self):
        bed = Bed(self, text=DRAFT + "the key is AKIA" + "A" * 16 + "\n")
        with self.assertRaises(council.CouncilRefused) as caught:
            bed.run(1)
        self.assertEqual(caught.exception.code, council.COUNCIL_OUTBOUND_REFUSED)
        self.assertEqual([one for one in os.listdir(bed.run_dir)
                          if one.startswith("answer-")], [])

    def test_two_families_missing_is_refused(self):
        bed = Bed(self, tier="T2", reviewers=[
            {"id": "r1", "model": "m1", "route": "worker",
             "chain": chain(("m1", "google")), "worker": bed_worker()},
            {"id": "r2", "model": "m2", "route": "worker",
             "chain": chain(("m2", "google")), "worker": bed_worker()}],
            chair={"id": "c1", "model": "m9", "route": "worker",
                   "chain": chain(("m9", "google")), "worker": bed_worker()})
        with self.assertRaises(council.CouncilRefused) as caught:
            bed.run(1)
        self.assertEqual(caught.exception.code, council.COUNCIL_POOL_REFUSED)

    def test_a_url_route_is_refused_by_name(self):
        bed = Bed(self, reviewers=[
            {"id": "r1", "model": "m1", "route": "url",
             "endpoint": "https://example.invalid/x", "key_env": "K",
             "chain": chain(("m1", "google"))}])
        with self.assertRaises(council.CouncilRefused) as caught:
            bed.run(1)
        self.assertEqual(caught.exception.code, council.COUNCIL_ROUTE_REFUSED)


def bed_worker():
    return {"agent": "council-r", "workspace": "", "run_dir": "",
            "delegate": FAKE}




class ReplayIsTheSame(unittest.TestCase):
    """The recorded path, byte for byte, before and after the split."""

    def test_a_replay_prints_the_same_bytes_twice(self):
        import contextlib
        import io
        folder = tempfile.mkdtemp(prefix="wire-f-replay-")
        self.addCleanup(shutil.rmtree, folder, True)
        lines = ["The runner starts one lane.", "It reads the store once."]
        expected = council._planted(lines, 1, "It is not the case that it "
                                             "reads.", 1)
        pair = sorted(expected[1])
        case = {"schema": "bvh.council.case/1", "case_id": "replay-1",
                "seed": 1, "artifact": {"kind": "plan", "tier": "T1"},
                "author": {"id": "a1", "family": "openai"},
                "reviewers": [{"id": "r1", "model": "m1", "route": "primary",
                               "chain": [{"model": "m1", "family": "google"}]}],
                "text_lines": lines,
                "contradiction": {"id": "c1", "line": 1,
                                  "statement": "It is not the case that it "
                                               "reads."},
                "rounds": [{"text_lines": lines,
                            "replies": {"r1": {
                                "type": "review",
                                "review": {"reviewer_id": "r1",
                                           "artifact_sha256":
                                           council.hash_text(lines),
                                           "verdict": "PASS", "findings": [],
                                           "contradiction_lines": pair,
                                           "model": "m1",
                                           "route": "primary"}}}}],
                "expected": {"rounds": 1, "calls": 1, "verdict": "PASS",
                             "action": "NONE", "extra_read": False}}
        path = os.path.join(folder, "case.json")
        with open(path, "w", encoding="utf-8", newline="\n") as one:
            json.dump(case, one)
        out = []
        for _ in range(2):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                council.main(["replay", "--case", path])
            out.append(stream.getvalue())
        self.assertEqual(out[0], out[1])
        self.assertIn('"verdict": "PASS"', out[0])



def deep_bed(case):
    """A T3 bed: three workers of two families and a chair (cap 2)."""
    reviewers = [
        {"id": "r%d" % n, "model": "m%d" % n, "route": "worker",
         "chain": chain(("m%d" % n, "google" if n % 2 else "meta")),
         "worker": {"delegate": FAKE}} for n in (1, 2, 3)]
    chair = {"id": "c1", "model": "m9", "route": "worker",
             "chain": chain(("m9", "meta"), ("m1", "google")),
             "worker": {"delegate": FAKE}}
    return Bed(case, tier="T3", reviewers=reviewers, chair=chair)


class TheAuthorsObjection(unittest.TestCase):
    """A finding reaches the redraft word for word, mid-loop and at the cap."""

    CLAIM = "the store is read twice, not once"

    def test_a_mid_loop_record_carries_the_claim_word_for_word(self):
        bed = deep_bed(self)
        bed.mode(mode="findings", text=self.CLAIM)
        record = bed.run(1)
        self.assertEqual(record["verdict"], "IN PROGRESS", record)
        self.assertTrue(record["open_findings"], record)
        self.assertEqual(record["open_findings"][0]["text"], self.CLAIM)

    def test_a_not_converged_record_carries_it_too(self):
        bed = Bed(self)
        bed.mode(mode="findings", text=self.CLAIM)
        record = bed.run(1)
        self.assertEqual(record["verdict"], "NOT CONVERGED", record)
        self.assertEqual(record["open_findings"][0]["text"], self.CLAIM)

if __name__ == "__main__":
    unittest.main()
