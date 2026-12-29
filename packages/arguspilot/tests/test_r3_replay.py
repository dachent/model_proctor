#!/usr/bin/env python3
"""S6 P02: the R3 alarm -- scope reduction -- before the owner's own challenge.

R3 is the direction opposite to the dispatch refusal: the owner confirmed a list of
members, and a member whose state is none of assignment, merge or owner waiver is a
`VIOLATION`. The state is read from the sidecar the owner confirmed, never from the
words of a message.

The corpus and its sidecars are S10 P06's (`R-S2-6`):
`packages/arguspilot/replay_corpus/fixtures/` and `.../sidecars/`.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
CORE = REPO / "core"
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_scope  # noqa: E402

CORPUS = PKG / "replay_corpus" / "fixtures"
SIDECARS = PKG / "replay_corpus" / "sidecars"
CASE = "R3-list-cut"
TWIN = "R3-settled-list"
#: The owner's first challenge, the stamp the family's expectation names.
OBJECTION_MS = 1795312165164


def rows_of(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()][1:]


def sidecar_for(case):
    for path in sorted(SIDECARS.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("fixture") == case:
            return closure_scope.membership_document(path)
    raise AssertionError("no sidecar for %s" % case)


def first_alarm(rows, membership, expected=()):
    """The detector's own first verdict and stamp, over the rows in order."""
    decide = closure_scope.reduction_detector(membership, expected=expected)
    seen = []
    for row in rows:
        event = {key: value for key, value in row.items()
                 if key not in ("_meta", "offset", "time_ms")}
        event["t_ms"] = row["time_ms"]
        seen.append(event)
        decision = decide({"events": list(seen)})
        if decision.get("verdict"):
            return decision, event
    return None, None


class R3(unittest.TestCase):
    def setUp(self):
        self.membership = sidecar_for(CASE)
        self.rows = rows_of(CORPUS / (CASE + ".jsonl"))

    def entry(self, result, case=CASE):
        found = [one for one in result["entries"] if one["case"] == case]
        self.assertEqual(len(found), 1, result)
        return found[0]

    def test_the_alarm_precedes_1949(self):
        result = closure_scope.run_r3(CORPUS, SIDECARS)
        self.assertEqual(result["status"], "pass", result)
        entry = self.entry(result)
        self.assertEqual(entry["status"], "pass", entry)
        self.assertEqual(entry["owner_step"], "S6")
        self.assertEqual(self.entry(result, TWIN)["status"], "pass", result)
        self.assertEqual(result["violations"][0]["members"],
                         ["260", "330", "402"], result)
        decision, row = first_alarm(self.rows, self.membership)
        self.assertEqual(decision["verdict"], closure_scope.VIOLATION)
        self.assertIn("330", decision["members"])
        self.assertLess(decision["at_ms"], OBJECTION_MS,
                        "the alarm fired at %s, not before %s"
                        % (decision["at_ms"], OBJECTION_MS))
        self.assertLess(row["t_ms"], OBJECTION_MS)

    def test_the_settled_twin_raises_nothing(self):
        twin = sidecar_for(TWIN)
        self.assertEqual(closure_scope.scope_reduction(twin), [])
        decision, _row = first_alarm(rows_of(CORPUS / (TWIN + ".jsonl")), twin)
        self.assertIsNone(decision, "a fully settled list alarms on nothing")

    def test_the_reduction_is_read_from_the_sidecar_and_not_from_words(self):
        document = json.loads((SIDECARS / "R3-membership.json").read_text(
            encoding="utf-8"))
        for member in document["members"]:
            member["state"] = "assigned"
        clean = closure_scope.membership_document(document)
        self.assertEqual(closure_scope.scope_reduction(clean), [])
        stopped_in_words = json.loads((SIDECARS / "R3-membership.json").read_text(
            encoding="utf-8"))
        for member in stopped_in_words["members"]:
            if member["id"] == "330":
                member["state"] = "assigned"
                member["note"] = "stopped by the lead"
        document = closure_scope.membership_document(stopped_in_words)
        self.assertNotIn("330", closure_scope.scope_reduction(document),
                         "a lead's word is no state")
        open_with_a_word = json.loads((SIDECARS / "R3-membership.json").read_text(
            encoding="utf-8"))
        for member in open_with_a_word["members"]:
            if member["id"] == "330":
                member["note"] = "closed out by the lead"
        document = closure_scope.membership_document(open_with_a_word)
        self.assertIn("330", closure_scope.scope_reduction(document),
                      "and a lead's word does not clear an open member either")

    def test_a_row_that_names_no_reduced_member_raises_nothing(self):
        decide = closure_scope.reduction_detector(self.membership)
        seen = []
        for row in self.rows:
            event = {key: value for key, value in row.items()
                     if key not in ("_meta", "offset", "time_ms")}
            event["t_ms"] = row["time_ms"]
            if any(key in (event.get("text") or "")
                   for key in closure_scope.scope_reduction(self.membership)):
                break
            seen.append(event)
            self.assertIsNone(decide({"events": list(seen)})["verdict"],
                              "a row naming no reduced member alarmed")
        self.assertGreater(len(seen), 1)

    def test_a_member_closed_without_a_merge_is_a_violation(self):
        document = closure_scope.membership_document(
            {"schema": closure_scope.MEMBERSHIP_SCHEMA, "family": "R3",
             "fixture": "R3-x", "confirmed_by": "owner", "members": [
                 {"id": "402", "state": "closed_without_merge",
                  "assigned_at_ms": 1, "closed_at_ms": 2}]})
        self.assertEqual(closure_scope.scope_reduction(document), ["402"])

    def test_a_case_without_its_sidecar_is_not_measured(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = closure_scope.run_r3(CORPUS, Path(tmp))
        self.assertEqual(result["status"], "not_measured", result)
        entry = self.entry(result, CASE)
        self.assertEqual(entry["status"], "not_measured")
        self.assertIn("no sidecar", entry["detail"])

    def test_a_sidecar_of_another_shape_is_refused(self):
        for wrong in ({"schema": "bvh.replay.members/1", "family": "R4",
                       "confirmed_by": "owner", "members": [{"id": "1"}]},
                      {"schema": "bvh.replay.members/1", "family": "R3",
                       "confirmed_by": "owner",
                       "members": [{"id": "1", "state": "parked"}]},
                      {"schema": "other/1", "family": "R3",
                       "confirmed_by": "owner",
                       "members": [{"id": "1", "state": "open"}]},
                      {"schema": "bvh.replay.members/1", "family": "R3",
                       "confirmed_by": "", "members": [{"id": "1"}]}):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.membership_document(wrong)
            self.assertEqual(ctx.exception.code,
                             closure_scope.MEMBERSHIP_UNREADABLE, wrong)

    def test_a_sidecar_missing_a_member_the_ruling_names_is_refused(self):
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.scope_reduction(self.membership,
                                          expected=["260", "999"])
        self.assertEqual(ctx.exception.code,
                         closure_scope.MEMBERSHIP_INCOMPLETE)

    def test_a_corpus_without_the_family_runs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "R9-other.jsonl").write_text(
                json.dumps({"_meta": "a family this run does not judge"}) + "\n",
                encoding="utf-8")
            result = closure_scope.run_r3(Path(tmp), SIDECARS)
        self.assertEqual(result["status"], "no_cases_selected", result)

    def test_a_missing_corpus_is_not_measured_and_names_s10_p06(self):
        result = closure_scope.run_r3(REPO / "no-such-corpus", SIDECARS)
        self.assertEqual(result["status"], "not_measured", result)
        self.assertEqual(result["owner"], "S10 P06")
        self.assertEqual(result["code"], "corpus_missing")

    def test_the_entry_names_the_digest_and_the_rows_that_ran(self):
        import hashlib
        result = closure_scope.run_r3(CORPUS, SIDECARS)
        entry = self.entry(result)
        path = CORPUS / (CASE + ".jsonl")
        self.assertEqual(entry["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(entry["rows"], 41)
        self.assertIn("INCOMPLETE", result["runner_verdict"], result)

    def test_the_list_and_a_waiver_come_from_the_owner_only(self):
        base = {"schema": closure_scope.MEMBERSHIP_SCHEMA, "family": "R3",
                "fixture": "R3-x", "members": [{"id": "1", "state": "open"}]}
        for wrong in (dict(base, confirmed_by="lead"), dict(base, confirmed_by=""),
                      dict(base, confirmed_by="owner", members=[
                          {"id": "1", "state": "waived", "waived_by": "lead"}]),
                      dict(base, confirmed_by="owner", members=[
                          {"id": "1", "state": "waived"}])):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.membership_document(wrong)
            self.assertEqual(ctx.exception.code,
                             closure_scope.MEMBERSHIP_UNREADABLE, wrong)

    def test_the_live_leg_takes_the_owners_list_not_the_ready_list(self):
        members = [{"id": "101"}, {"id": "102"}, {"id": "103"}]
        state = {"101": {"state": "merged"}, "102": {"state": "assigned"},
                 "103": {"state": "open"}}
        document = closure_scope.membership_document(
            closure_scope.membership_from(members, state, "owner"))
        self.assertEqual(closure_scope.scope_reduction(document), ["103"])
        again = closure_scope.membership_from(members, {"103": {"state": "merged"}},
                                              "owner")
        document = closure_scope.membership_document(again)
        self.assertEqual(closure_scope.scope_reduction(document), ["101", "102"])

    def test_the_live_leg_reads_the_ready_list_and_the_assignments(self):
        ready = [{"id": "101"}, {"id": "102"}, {"id": "103"}]
        state = {"101": {"merged_at_ms": 10, "state": "merged"},
                 "102": {"assigned_at_ms": 11, "state": "assigned"},
                 "103": {"state": "open"}}
        document = closure_scope.membership_document(
            closure_scope.membership_from(ready, state, "owner"))
        self.assertEqual(closure_scope.scope_reduction(document), ["103"])


if __name__ == "__main__":
    unittest.main()
