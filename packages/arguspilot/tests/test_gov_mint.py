"""PLN-4's mint at dispatch, and the runner's verify, as one path.

The governor mints `arguspilot.assignment/v1` when it starts a lane — bound to the
ticket, the plan digest and locator, the lane (the branch and worktree it works)
and the run whose lease it took — and writes the text where `runner.py
verify-assignment` reads it, beside the key the verifier signs with. The two are
the same fact seen from each side, so the tests drive the tick and then the
runner as a process:

  * the governor's own assignment verifies;
  * one a lane signed with its own key refuses (it holds no signing key);
  * an old one refuses (past its expiry);
  * one for another ticket refuses.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"
RUNNER = gov_kit.REPO / "harnesses" / "kimi-code" / "runner" / "runner.py"


class Minted(GovCase):
    def start(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        report = self.tick(governor)
        started = [one for one in report.dispatch["started"]
                   if one["target"] == "t-1"]
        self.assertEqual(len(started), 1, report.dispatch)
        return governor, started[0]

    def verify(self, text, key, *, ticket=TICKET, digest=None, run_id=None,
               now=None):
        argv = [sys.executable, str(RUNNER), "verify-assignment",
                "--text-file", str(text), "--key-file", str(key),
                "--ticket", ticket, "--lane", LANE,
                "--run-id", run_id or "run-1",
                "--plan-locator", "comment:1",
                "--plan-digest", digest or "0" * 64]
        if now:
            argv += ["--now", now]
        done = subprocess.run(argv, capture_output=True, text=True)
        return done.returncode, json.loads(done.stdout or "{}")

    def test_the_governors_assignment_verifies_through_the_runner(self):
        import mint
        governor, started = self.start()
        text = mint.text_path(governor.config, TICKET)
        key = mint.key_path(governor.config)
        self.assertTrue(text.is_file(), "the mint wrote no text beside the run")
        self.assertTrue(key.is_file(), "the mint wrote no signing key")
        run_id = started["run"]["run_id"]
        code, answer = self.verify(text, key, digest=started["plan"],
                                   run_id=run_id)
        self.assertEqual(code, 0, answer)
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["ticket_key"], TICKET)
        self.assertEqual(answer["lane"], LANE)
        self.assertEqual(answer["run_id"], run_id)
        # the event names what it was bound to
        rows = [row for row in gov_kit.events(self.conn, "assignment_start")
                if row["entity_id"] == answer["assignment_id"]]
        self.assertEqual(len(rows), 1, "one mint, one binding event")
        fact = [row for row in gov_kit.events(self.conn, "assignment_mint")
                if row["entity_id"] == answer["assignment_id"]]
        self.assertEqual(len(fact), 1, "the mint's own nonce event (D8)")
        payload = json.loads(rows[0]["payload"])
        self.assertEqual(payload["ticket_key"], TICKET)
        self.assertEqual(payload["digest"], started["plan"])
        self.assertTrue(payload["lease_id"], "the run's lease is named")
        self.assertTrue(payload["worktree"], "the worktree is named")
        self.assertEqual(payload["text_path"], str(text))

    def test_an_assignment_a_lane_signed_itself_is_refused(self):
        import assignment
        import mint
        governor, started = self.start()
        key = mint.key_path(governor.config)
        self.assertTrue(key.is_file())
        one = assignment.mint(
            None, type("B", (), {"locator": "comment:1",
                                 "digest": started["plan"]})(),
            ticket_key=TICKET, lane=LANE, run_id=started["run"]["run_id"],
            request_id="req-lane", nonce="nonce-lane", key="a lane's own key")
        forged = Path(self.roots.tmp) / "forged.text"
        forged.write_text(one.text(), encoding="utf-8")
        code, answer = self.verify(forged, key, digest=started["plan"],
                                   run_id=started["run"]["run_id"])
        self.assertEqual(code, 4, answer)
        self.assertEqual(answer["code"], "grant_missing")
        self.assertIn("signature", answer["detail"])

    def test_an_old_assignment_is_refused(self):
        import mint
        governor, started = self.start()
        text = mint.text_path(governor.config, TICKET)
        key = mint.key_path(governor.config)
        code, answer = self.verify(text, key, digest=started["plan"],
                                   run_id=started["run"]["run_id"],
                                   now="2027-06-01T00:00:00")
        self.assertEqual(code, 4, answer)
        self.assertEqual(answer["code"], "grant_expired")

    def test_doctor_states_the_keys_limit(self):
        import ops
        governor, _started = self.start()
        answer = ops.doctor(self.roots.state, db_path=self.roots.db)
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertIn("assignment_key", rows)
        self.assertIn("readable", rows["assignment_key"]["value"])
        self.assertIn("stated", rows["assignment_key"]["value"])
        self.assertEqual(rows["assignment_key"]["state"], "OK")

    def test_an_assignment_for_another_ticket_is_refused(self):
        import mint
        governor, started = self.start()
        code, answer = self.verify(mint.text_path(governor.config, TICKET),
                                   mint.key_path(governor.config),
                                   ticket="PROJ-999", digest=started["plan"],
                                   run_id=started["run"]["run_id"])
        self.assertEqual(code, 4, answer)
        self.assertEqual(answer["code"], "grant_missing")


if __name__ == "__main__":
    unittest.main()
