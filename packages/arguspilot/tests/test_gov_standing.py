#!/usr/bin/env python3
"""The standing-rules register on the real governor tick (GOV-5, CTL-7).

The register is read once per tick from the repository the module ships in
(`docs/controls/rule-register.json`), its `policy` names the languages a turn is
checked against, and a register that cannot be read or whose active rules
conflict refuses every start with a named code and one page. The start's order
text takes the rendered block from `standing_rules.render(...)`.

Every test is the shipped path: `gov_kit.GovCase` builds `tick.Governor` on the
fake adapter family and the tick is `run_tick()`; the register is a file the
tick reads, never a value the test hands a function.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_standing.py" -v
"""
import json
import shutil
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402

TICKET = adapter_doubles.TICKET
GERMAN = ("Der Ablauf ist abgeschlossen und die Pruefung ist fertig und der "
          "Bericht ist geschrieben worden und die Ablage ist geordnet und die "
          "Sitzung ist beendet worden.")


def _real_register():
    path = gov_kit.REPO / "docs" / "controls" / "rule-register.json"
    return json.loads(path.read_text(encoding="utf-8"))


class Base(GovCase):
    def register_root(self, document):
        """A repository root whose register is this document (nothing else)."""
        root = Path(self.roots.tmp) / "register-root"
        folder = root / "docs" / "controls"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "rule-register.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8")
        self.addCleanup(shutil.rmtree, root, True)
        return str(root)

    def page_comments(self, governor):
        return [one for one in governor._raw_tracker.comments.get(TICKET, ())
                if "standing-rules register" in str(one.body)]

    def refused(self, report, code):
        rows = [one for one in report.dispatch["refused"]
                if one.get("code") == code]
        self.assertTrue(rows, report.dispatch)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        return rows


class Refusal(Base):
    def test_a_conflicting_register_refuses_every_start_and_pages_once(self):
        document = _real_register()
        # two active rules pin one key to two values: a conflict, not a shape
        document["rules"][1]["config_key"] = "ci.python_version"
        document["rules"][1]["required_value"] = "3.11"
        governor = self.governor(register=self.register_root(document))
        first = self.tick(governor)
        self.refused(first, "rules_conflict")
        self.assertEqual(first.standing["state"], "refused", first.standing)
        self.assertEqual(first.standing["code"], "rules_conflict")
        self.assertEqual(len(self.page_comments(governor)), 1)
        second = self.tick(governor)
        self.refused(second, "rules_conflict")
        self.assertEqual(len(self.page_comments(governor)), 1,
                         "the same condition was paged twice")

    def test_a_bad_register_refuses_every_start(self):
        document = _real_register()
        document["rules"][0].pop("text")
        governor = self.governor(register=self.register_root(document))
        report = self.tick(governor)
        self.refused(report, "rule_register_shape")
        self.assertEqual(report.standing["state"], "refused")
        self.assertEqual(len(self.page_comments(governor)), 1)

    def test_a_good_register_lets_the_start_through(self):
        governor = self.governor(register=self.register_root(_real_register()))
        report = self.tick(governor)
        self.assertEqual(report.standing["state"], "ok", report.standing)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(self.page_comments(governor), [])


class Languages(Base):
    def _german_turn(self, governor):
        report = self.tick(governor)
        sid = report.dispatch["started"][0]["session_id"]
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-de", {"content": [{"type": "text",
                                                "text": GERMAN}]})
        fake.finish(sid, "completed")
        second = self.tick(governor)
        rows = [json.loads(row["payload"]) for row in
                gov_kit.events(self.conn, "turn_check")]
        self.assertTrue(rows, "no turn was checked")
        return second, rows[-1]

    def test_the_project_languages_are_the_turn_policy(self):
        document = _real_register()
        document["policy"] = {"languages": ["en", "de"],
                              "source": "the project's register"}
        governor = self.governor(register=self.register_root(document))
        report, payload = self._german_turn(governor)
        self.assertIn("LANGUAGE: en, de only", report.standing["canary"])
        self.assertFalse(payload["language"]["halt"],
                         "the register's language was not the turn's policy")

    def test_the_default_register_halts_the_same_turn(self):
        report, payload = self._german_turn(self.governor())
        self.assertIn("LANGUAGE: en only", report.standing["canary"])
        self.assertTrue(payload["language"]["halt"])


class Canary(Base):
    def test_the_tick_renders_the_register_for_the_start(self):
        governor = self.governor()
        report = self.tick(governor)
        canary = report.standing.get("canary")
        self.assertTrue(canary, report.standing)
        self.assertTrue(canary.startswith("STANDING RULES\n"), canary)
        self.assertIn("Agent rules live only in this root", canary)
        self.assertIn("LANGUAGE: en only", canary)
        self.assertEqual(report.as_dict()["standing"]["state"], "ok")


if __name__ == "__main__":
    unittest.main()
