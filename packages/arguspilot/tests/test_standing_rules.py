"""The per-turn language canary: a foreign turn halts, a borrowed word does not
(GOV-5, OM1-19; the lead's ruling 5)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
import standing_rules  # noqa: E402

GERMAN = ("Der Bericht ist fertig und die Datei ist geschrieben. "
          "Die Pruefung laeuft und der Lauf endet heute.")
RUSSIAN = ("Отчет готов и файл записан, проверка идет и закончится сегодня "
           "вечером после сборки.")
ENGLISH_WITH_QUOTE = ('The log ended with "Danke schön" and then the file '
                      'was closed.')
ENGLISH_WITH_NAME = "Ask Meier about the Danish word hygge before the run."
STATUS_LINE = "Status: PR 195 merged. S8 repair. S9 review. CI green."
SHELL_LINE = "C:\\tools\\runner.exe --env BVH_STATE=C:\\state run --ticket S-9"
DUTCH = "De rapportage is klaar en het bestand is geschreven."


class Language(unittest.TestCase):
    def test_a_foreign_turn_halts_and_counts_a_model_fault(self):
        counter = {}
        for text in (GERMAN, RUSSIAN):
            verdict = standing_rules.check_turn(text, counter=counter,
                                                turn_id="t-1")
            self.assertTrue(verdict["halt"], text)
            self.assertEqual(verdict["fault"], "model_fault")
            self.assertTrue(verdict["counted"])
        self.assertEqual(counter["model_fault"], 2)

    def test_the_halt_replaces_the_turn_output(self):
        text = standing_rules.render_turn(GERMAN)
        self.assertTrue(text.startswith(standing_rules.HALT))
        self.assertNotIn("Bericht", text)

    def test_a_quoted_foreign_output_in_an_english_turn_does_not_halt(self):
        verdict = standing_rules.check_turn(ENGLISH_WITH_QUOTE)
        self.assertFalse(verdict["halt"])
        self.assertEqual(verdict["language"], "en")

    def test_a_foreign_word_or_name_in_an_english_turn_does_not_halt(self):
        verdict = standing_rules.check_turn(ENGLISH_WITH_NAME)
        self.assertFalse(verdict["halt"])

    def test_a_status_line_and_a_shell_line_are_not_foreign(self):
        for text in (STATUS_LINE, SHELL_LINE,
                     "PR 195 merged, S8 repair, tests green, CI green."):
            verdict = standing_rules.check_turn(text)
            self.assertFalse(verdict["halt"], text)
            self.assertIn(verdict["language"], ("en", "unknown"))

    def test_short_german_with_two_function_words_halts(self):
        verdict = standing_rules.check_turn(
            "Fertig. Alle Tests sind gruen.")
        self.assertTrue(verdict["halt"])
        self.assertEqual(verdict["language"], "de")

    def test_english_with_names_and_accents_does_not_halt(self):
        verdict = standing_rules.check_turn(
            "José reviewed the café report and the run is green.")
        self.assertFalse(verdict["halt"])
        self.assertEqual(verdict["language"], "en")

    def test_dutch_is_reported_other_and_halts(self):
        second = standing_rules.check_turn(
            "De Tests zijn klaar en de wijziging staat nu in de hoofdtak.")
        self.assertEqual(second["language"], "other")
        verdict = standing_rules.check_turn(DUTCH)
        self.assertTrue(verdict["halt"])
        self.assertEqual(verdict["language"], "other")

    def test_a_short_turn_is_unknown_and_does_not_halt(self):
        verdict = standing_rules.check_turn("Danke schön")
        self.assertEqual(verdict["language"], "unknown")
        self.assertFalse(verdict["halt"])

    def test_the_allowed_language_is_the_policy_not_a_constant(self):
        verdict = standing_rules.check_turn(
            "Der Bericht ist fertig und die Datei ist geschrieben.",
            languages=["de"])
        self.assertFalse(verdict["halt"])
        self.assertEqual(verdict["language"], "de")


class Rule(unittest.TestCase):
    def test_the_canary_reads_the_register_and_names_its_rule(self):
        loaded = standing_rules.load_rules(REPO_ROOT)
        self.assertGreaterEqual(len(loaded["rules"]), 1)
        text = standing_rules.render(loaded["rules"],
                                     languages=loaded["languages"],
                                     policy=loaded["policy"])
        self.assertTrue(text.startswith("STANDING RULES\n"))
        self.assertIn("LANGUAGE: en only (from CTL-7 default)", text)

    def test_an_unreadable_register_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="rules-") as scratch:
            with self.assertRaises(standing_rules.RuleRefused) as caught:
                standing_rules.load_rules(Path(scratch))
        self.assertTrue(caught.exception.code)

    def test_a_policy_with_no_language_is_refused(self):
        with self.assertRaises(standing_rules.RuleRefused) as caught:
            standing_rules.load_rules(REPO_ROOT,
                                      policy={"languages": []})
        self.assertEqual(caught.exception.code, "rules_shape")


class Shipped(unittest.TestCase):
    def test_the_cli_halts_a_foreign_turn(self):
        with tempfile.TemporaryDirectory(prefix="rules-") as scratch:
            turn = Path(scratch) / "turn.txt"
            turn.write_text(GERMAN, encoding="utf-8")
            done = run_module("standing_rules.py", "check", "--turn", str(turn))
        self.assertEqual(done.returncode, 1, done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["halt"])
        self.assertEqual(answer["fault"], "model_fault")
        self.assertEqual(answer["code"], "model_fault")

    def test_the_cli_renders_the_register(self):
        done = run_module("standing_rules.py", "rules",
                          "--register", str(REPO_ROOT))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("LANGUAGE:", done.stdout)


if __name__ == "__main__":
    unittest.main()
