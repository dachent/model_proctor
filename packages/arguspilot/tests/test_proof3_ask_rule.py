#!/usr/bin/env python3
"""AUT-7#4 at the shipped command: the owner's rule is never offered back.

The clause (plan line 167): the owner's verbatim rule "is **never re-offered as
an option** or as 'a decision still yours'". The reader's objection to the
pinned node was its shape: the filter's answer was indexed and the mutant raised
`IndexError` before any equality ran, so the red line never said what was wrong.

This file drives `python packages/arguspilot/ask.py filter` as a process, with a
real store, the harness's own rule register and a config, and asserts the
answer's *list of refused codes* — the equality that fails first when the
option check at `ask.py`'s `_rule_check` is cut.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_ask_rule.py" -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PKG = _HERE.parent
REPO = PKG.parents[1]
CORE = REPO / "core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

CLI = PKG / "ask.py"

#: The register's one ruled rule: the owner's own words, as the register keeps
#: them (`docs/controls/rule-register.json`, `rule_register.load`).
RULE = {"id": "owner-rule-merge",
        "rank": 1,
        "cites": "AUT-7",
        "locator": {"heading": "Rules", "quote": "never merge"},
        "text": "never merge without a recorded verdict",
        "config_key": "merge.verdict",
        "required_value": ["recorded"],
        "default_source": {"module": "core/x.py", "attr": "X"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-ask-"))
        self.addCleanup(self._tidy)
        self.state = self.tmp / "state"
        self.state.mkdir()
        import state_schema
        conn = state_schema.open_control(self.state / "control.db", create=True)
        conn.close()
        self.rules = self.tmp / "rules"
        (self.rules / "docs" / "controls").mkdir(parents=True)
        (self.rules / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "bvh.rules/1", "rules": [RULE]}),
            encoding="utf-8")
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps({
            "project_id": "harness", "owner_shell": "powershell",
            "agent_tools": ["run_tests"],
            "owner_only_steps": ["merge"]}), encoding="utf-8")

    def _tidy(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def filter(self, ask):
        path = self.tmp / "ask.json"
        path.write_text(json.dumps(ask), encoding="utf-8")
        env = {key: value for key, value in __import__("os").environ.items()
               if not key.upper().startswith("PYTHON")}
        env["PYTHONIOENCODING"] = "utf-8"
        done = subprocess.run(
            [sys.executable, "-B", str(CLI), "filter",
             "--state", str(self.state), "--ask", str(path),
             "--config", str(self.config), "--repo", str(self.rules)],
            capture_output=True, text=True, timeout=180, env=env)
        try:
            body = json.loads(done.stdout)
        except ValueError:
            self.fail("the command printed no JSON: rc=%r out=%r err=%r"
                      % (done.returncode, done.stdout[-800:], done.stderr[-800:]))
        return done, body


class Option(Base):
    def question(self, options):
        return {"kind": "question", "questions": [
            {"id": "q-1", "kind": "decision",
             "text": "Which way should the lane take?",
             "options": options}]}

    def test_the_owner_rule_offered_as_an_option_is_refused_and_not_shown(self):
        # the option is the rule's own words: the filter must not hand the owner
        # back the decision the rule already made
        done, body = self.filter(self.question(
            ["never merge without a recorded verdict", "the drop folder"]))
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertTrue(body.get("ok"), body)
        self.assertEqual([one["code"] for one in body["refused"]],
                         ["ask_owner_rule_option"], body)
        self.assertEqual([one["id"] for one in body["refused"]], ["q-1"], body)
        self.assertIn(RULE["id"], body["refused"][0]["detail"], body)
        self.assertTrue(body["nothing"], body)
        self.assertEqual(body["rendered"], "", body)

    def test_the_rule_in_another_case_is_the_same_option(self):
        # the clause's rule is on the words: the same sentence in another case,
        # with punctuation, is still the rule offered back
        done, body = self.filter(self.question(
            ["NEVER MERGE WITHOUT A RECORDED VERDICT!", "the drop folder"]))
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertEqual([one["code"] for one in body["refused"]],
                         ["ask_owner_rule_option"], body)

    def test_a_question_beside_the_rule_is_still_shown(self):
        # the control: a question whose options say nothing about the rule is
        # kept, so the refusal above is the rule's and not the filter's mood
        done, body = self.filter(self.question(
            ["the drop folder", "the inbox folder"]))
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertEqual(body["refused"], [], body)
        self.assertIn("QUESTION q-1", body["rendered"], body)


if __name__ == "__main__":
    unittest.main()
