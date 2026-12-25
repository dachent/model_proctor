"""The ask template: a hard blocker is first and alone (P3-35, AUT-5)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import ask  # noqa: E402


def blocker_ask(**changes):
    body = {
        "kind": "question",
        "blocker": {"text": "A ledger write is refused by the store.",
                    "why": "the lane cannot land anything until it is cleared",
                    "source": "ledger event ev-17 at 09:12"},
        "questions": [{"id": "q-1", "text": "Which key should the lane read?",
                       "options": ["key one", "key two"]}],
        "command": {"rendered": "Get-ChildItem C:\\drop"},
        "deadline": "today 17:00",
    }
    body.update(changes)
    return body


class Template(unittest.TestCase):
    def test_a_blocker_is_first_and_alone(self):
        text = ask.render_ask(blocker_ask())
        lines = text.splitlines()
        self.assertEqual(lines[0],
                         "BLOCKER: A ledger write is refused by the store.")
        self.assertIn("why: the lane cannot land anything until it is cleared",
                      lines)
        self.assertIn(ask.ALONE, lines)
        # nothing else is asked: no question, no option, no command
        self.assertNotIn("Which key should the lane read?", text)
        self.assertNotIn("key one", text)
        self.assertNotIn("Get-ChildItem", text)

    def test_a_blocker_beats_an_earlier_question_in_the_input_order(self):
        text = ask.render_ask(blocker_ask())
        self.assertLess(text.index("BLOCKER"), text.index("deadline"))

    def test_no_blocker_renders_the_questions_and_options(self):
        body = blocker_ask()
        body.pop("blocker")
        text = ask.render_ask(body)
        self.assertTrue(text.startswith("QUESTION q-1\n"))
        self.assertIn("1. key one", text)
        self.assertIn("2. key two", text)
        self.assertTrue(text.rstrip().endswith("deadline: today 17:00"))

    def test_a_second_blocker_is_one_refusal_not_a_merged_message(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.render_ask({"kind": "question",
                            "blocker": {"text": "one", "why": "a"},
                            "blockers": [{"text": "two"}],
                            "questions": [{"id": "q", "text": "t",
                                           "options": ["o"]}]})
        self.assertEqual(caught.exception.code, "ask_shape")


class Shapes(unittest.TestCase):
    def refuse(self, body, code="ask_shape"):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.render_ask(body)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_an_empty_option_list_is_one_typed_refusal(self):
        self.refuse({"kind": "question",
                     "questions": [{"id": "q-1", "text": "t", "options": []}]})

    def test_an_option_with_its_own_marker_is_refused(self):
        self.refuse({"kind": "question",
                     "questions": [{"id": "q-1", "text": "t",
                                    "options": ["1. already numbered"]}]})

    def test_a_number_for_an_id_is_one_typed_refusal(self):
        self.refuse({"kind": "question",
                     "questions": [{"id": 7, "text": "t", "options": ["o"]}]})

    def test_one_question_twice_is_refused(self):
        question = {"id": "q-1", "text": "t", "options": ["o"]}
        self.refuse({"kind": "question", "questions": [question, dict(question)]})

    def test_a_padded_line_is_refused(self):
        self.refuse({"kind": "question",
                     "questions": [{"id": "q-1", "text": "first\n  indented",
                                    "options": ["o"]}]})

    def test_an_ask_with_nothing_in_it_is_refused(self):
        self.refuse({"kind": "question", "questions": []})

    def test_an_unknown_kind_is_refused(self):
        self.refuse({"kind": "shout", "questions": [
            {"id": "q-1", "text": "t", "options": ["o"]}]})


class Shipped(unittest.TestCase):
    def write(self, folder, body):
        path = Path(folder) / "ask.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def test_the_cli_renders_a_blocker_alone(self):
        with tempfile.TemporaryDirectory(prefix="ask-") as scratch:
            path = self.write(scratch, blocker_ask())
            done = run_module("ask.py", "render", "--ask", str(path))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("BLOCKER:"))

    def test_the_cli_refuses_a_broken_file_with_a_code_not_a_traceback(self):
        with tempfile.TemporaryDirectory(prefix="ask-") as scratch:
            path = Path(scratch) / "ask.json"
            path.write_text("{not json", encoding="utf-8")
            done = run_module("ask.py", "render", "--ask", str(path))
        self.assertEqual(done.returncode, 1)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "ask_unreadable")
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
