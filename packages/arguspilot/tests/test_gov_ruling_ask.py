#!/usr/bin/env python3
"""AUT-7: a ruling question is produced, and a measurement that cannot tell the
candidates apart is refused before the owner sees it.

The core rule was tested; the ask-side branch (`ask.py`:
`ask_measurement_not_discriminating`) was reached by no caller, and no shipped
caller sent a `ruling` question at all. `gov/owner_asks.py` asks it for every
definitional ruling the register holds undecided, and the filter measures the
ruling first, through `definitional.Definitional`, as an ordinary worker process
against the sprint branch:

  * a script whose two candidates print the same value in two spellings (`1` and
    `"1"`) is refused by name, and nothing is written to the owner;
  * the same ruling with a script that tells the candidates apart is asked: the
    question and both candidates reach the ticket's thread.

The repository, script and branch are the fixture's own real ones: the ruling is
registered through the register's writer at a commit on the clone's base branch.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_ruling_ask.py" -v
"""
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
BASE_REF = gov_kit.adapter_doubles.BASE_REF
SCRIPT = ("import json, sys\n"
          "body = json.load(sys.stdin)\n"
          "print(json.dumps(body['parameters']['value']))\n")


class Base(GovCase):
    """The clone on the base branch, one script committed there, one ruling."""

    def commit_script(self, candidates, text=SCRIPT):
        repo, _sha = self.roots.checkout()
        root = Path(repo)
        (root / "measure.py").write_text(text, encoding="utf-8", newline="\n")
        (root / "measure.py.candidates.json").write_text(
            json.dumps(candidates), encoding="utf-8", newline="\n")
        git = gov_kit.real_git()
        env = gov_kit._git_env(git)
        for args in (["add", "measure.py", "measure.py.candidates.json"],
                     ["commit", "--quiet", "-m", "a measurement script"]):
            done = subprocess.run([git] + args, cwd=str(root),
                                  capture_output=True, text=True, timeout=300,
                                  env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
        sha = subprocess.run([git, "rev-parse", "HEAD"], cwd=str(root),
                             capture_output=True, text=True, timeout=120,
                             env=env).stdout.strip()
        digest = hashlib.sha256((root / "measure.py").read_bytes()).hexdigest()
        return sha, digest

    def register(self, candidates, question="which unit does the record use?"):
        import definitional
        sha, digest = self.commit_script(candidates)
        reader = definitional.Definitional(self.governor_register())
        return reader.record_definitional(ifc.DefinitionalRuling(
            ruling_id="RU-1", question=question,
            owner_verbatim="the owner's rule for the record",
            candidates=tuple(candidates), measurement_script="measure.py",
            measurement_script_sha256=digest, measurement_script_commit=sha))

    def governor_register(self):
        import grant_register
        import ledger as ledger_module
        return grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))

    def comments(self, governor):
        return [one.body for one in
                governor._raw_tracker.read_comments(TICKET)]


class NotDiscriminating(Base):
    def test_one_value_for_every_candidate_is_refused_and_not_shown(self):
        # `1` and `"1"` are two canonical values and one printed number: the
        # core's run passes and the ask's own check is what refuses it
        self.register({"one": {"value": 1}, "two": {"value": "1"}})
        governor = self.governor()
        report = self.tick(governor)
        owner = report.asks["owner"]
        codes = [one.get("code") for one in owner["refused"]]
        self.assertIn("ask_measurement_not_discriminating", codes, owner)
        self.assertEqual(owner["asked"], [], owner)
        self.assertFalse([body for body in self.comments(governor)
                          if "which unit" in body], self.comments(governor))


class Discriminating(Base):
    def test_a_measurement_that_tells_them_apart_is_asked(self):
        self.register({"one": {"value": 1}, "two": {"value": 2}})
        governor = self.governor()
        report = self.tick(governor)
        owner = report.asks["owner"]
        self.assertEqual([one["id"] for one in owner["asked"]], ["ruling:RU-1"],
                         owner)
        self.assertEqual(owner["asked"][0]["state"], "delivered", owner)
        bodies = self.comments(governor)
        shown = [body for body in bodies if "which unit" in body]
        self.assertEqual(len(shown), 1, bodies)
        self.assertIn("one", shown[0])
        self.assertIn("two", shown[0])


if __name__ == "__main__":
    unittest.main()
