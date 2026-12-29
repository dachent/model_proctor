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
        # the page holds the exact line the owner writes back, one per candidate
        self.assertIn("RULING RU-1 one", shown[0])
        self.assertIn("RULING RU-1 two", shown[0])


class Counts(Base):
    """AUT-7: a delivered question costs no process and no row while it stands."""

    def test_three_ticks_measure_and_record_once(self):
        self.register({"one": {"value": 1}, "two": {"value": 2}})
        governor = self.governor()
        for index in range(3):
            report = self.tick(governor)
            owner = report.asks["owner"]
            if index == 0:
                self.assertEqual([one["id"] for one in owner["asked"]],
                                 ["ruling:RU-1"], owner)
            else:
                self.assertEqual(owner["asked"], [], owner)
                self.assertEqual(owner["settled"], ["ruling:RU-1"], owner)
        conn = governor.store().connection()
        measurements = conn.execute(
            "SELECT COUNT(*) FROM measurements WHERE definitional_id='RU-1'"
        ).fetchone()[0]
        self.assertEqual(measurements, 1, "the question was measured again")
        asked = conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='ask' AND "
            "entity_id='RU-1'").fetchone()[0]
        self.assertEqual(asked, 1, "the question was recorded again")
        bodies = self.comments(governor)
        self.assertEqual(len([body for body in bodies if "which unit" in body]),
                         1, bodies)


OWNER = "000000000000000000000001"
GOVERNOR = "000000000000000000000009"


class Owner(Base):
    """The owner's project and thread, for the answer tests."""

    """AUT-7: the owner's own `RULING <id> <candidate>` line decides the ruling."""

    def project(self):
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ")
        body["tracker"]["owner"] = OWNER
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def owner_governor(self):
        governor = self.governor(project=self.project())
        governor._raw_tracker.author = GOVERNOR
        return governor

    def hold(self, governor):
        import grant_register
        register = grant_register.AuthorityRegister(governor.store())
        return register.place_hold(
            "ticket:" + TICKET, "the owner is reading the ruling",
            "jira:comment:9700", [ifc.HoldPredicate("at_green", at_id="AT-9")])

    def answer(self, governor, body, comment_id="4100"):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(comment_id, OWNER, "2026-12-26T00:00:00", body=body,
                        key=TICKET))

    def line_from_the_page(self, governor, wanted):
        """The exact line the page offers, as an owner pasting it back would."""
        bodies = self.comments(governor)
        page = [body for body in bodies if "which unit" in body]
        self.assertEqual(len(page), 1, bodies)
        lines = [line.strip() for line in page[0].splitlines()]
        self.assertIn(wanted, lines, lines)
        return wanted

class Decides(Owner):
    """AUT-7: the owner's own `RULING <id> <candidate>` line decides the ruling."""

    def test_the_owners_line_closes_the_ruling_and_the_question_stops(self):
        self.register({"one": {"value": 1}, "two": {"value": 2}})
        governor = self.owner_governor()
        self.hold(governor)
        report = self.tick(governor)
        self.assertEqual([one["id"] for one in report.asks["owner"]["asked"]],
                         ["ruling:RU-1"], report.asks["owner"])
        self.answer(governor, self.line_from_the_page(governor, "RULING RU-1 two"))
        report = self.tick(governor)
        decided = report.asks["owner"]["decided"]
        self.assertEqual([one["state"] for one in decided], ["ruling_decided"],
                         decided)
        self.assertEqual(decided[0]["source"], "jira:comment:4100", decided)
        conn = governor.store().connection()
        row = conn.execute("SELECT condition_state, chosen_candidate FROM "
                           "definitional_rulings WHERE id='RU-1'").fetchone()
        self.assertEqual((row[0], row[1]), ("CLOSED", "two"), dict(row))
        # the question is not asked again: the ruling is decided
        self.assertEqual([one for one in report.asks["owner"]["asked"]
                          if one["id"] == "ruling:RU-1"], [], report.asks["owner"])


class NotAnAct(Owner):
    """AUT-7: a quoted, listed or prose line is text, never the answer."""

    def not_decided(self, body, comment_id):
        self.register({"one": {"value": 1}, "two": {"value": 2}})
        governor = self.owner_governor()
        self.hold(governor)
        self.tick(governor)                     # the question is out
        self.answer(governor, body, comment_id=comment_id)
        report = self.tick(governor)
        self.assertEqual(report.asks["owner"]["decided"], [], report)
        row = governor.store().connection().execute(
            "SELECT condition_state FROM definitional_rulings WHERE id='RU-1'"
        ).fetchone()
        self.assertEqual(row[0], "OPEN")
        return report

    def test_a_quoted_line_decides_nothing(self):
        self.not_decided("> RULING RU-1 two", "4201")

    def test_a_listed_line_decides_nothing(self):
        self.not_decided("- RULING RU-1 two", "4202")

    def test_a_line_beside_prose_decides_nothing(self):
        self.not_decided("RULING RU-1 two" + chr(10) + "thanks!", "4203")


if __name__ == "__main__":
    unittest.main()
