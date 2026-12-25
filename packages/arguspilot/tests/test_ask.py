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


class Filter(unittest.TestCase):
    def context(self, **changes):
        body = {"project": "harness", "rules": [], "capabilities": [],
                "authority_steps": [], "authority_actions": [],
                "answered": [], "sources": {},
                "owner": {"shell": "powershell", "recorded_at": "now"}}
        body.update(changes)
        return body

    def question(self, **changes):
        body = {"id": "q-1", "text": "Which path should the lane read?",
                "options": ["the drop folder", "the inbox folder"]}
        body.update(changes)
        return body

    def ask(self, questions=None, **changes):
        body = {"kind": "question", "questions": questions or [self.question()]}
        body.update(changes)
        return body

    def test_an_answered_question_is_not_asked_twice(self):
        question = self.question()
        for row in ({"question_id": "q-1"},
                    {"question_id": "other",
                     "digest": ask._question_digest(question["text"])}):
            with self.assertRaises(ask.AskRefused) as caught:
                ask.filter_ask(self.ask(), self.context(answered=[row]))
            self.assertEqual(caught.exception.code, "ask_already_answered")

    def test_a_ruled_owner_rule_is_never_an_option(self):
        rule = {"id": "own-1", "text": "never merge without a recorded verdict"}
        for question in (
                self.question(text="What should the lane do next?",
                              options=["merge without a recorded verdict"]),
                self.question(text="Is this fine?",
                              options=["merging without a recorded verdict"]),
                self.question(text="never merge without a recorded verdict",
                              options=["yes", "no"])):
            with self.assertRaises(ask.AskRefused) as caught:
                ask.filter_ask(self.ask([question]), self.context(rules=[rule]))
            self.assertEqual(caught.exception.code, "ask_owner_rule_option")

    def test_a_step_the_agent_can_do_is_refused(self):
        question = self.question(
            text="Please run the suite.",
            options=["yes", "no"],
            step={"kind": "run", "what": "run the suite", "tool": "run_tests"})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask(self.ask([question]),
                           self.context(capabilities=["run_tests"]))
        self.assertEqual(caught.exception.code, "ask_agent_can_do")

    def test_a_signature_ask_on_a_non_authority_step_is_refused(self):
        question = self.question(
            text="Sign the note.",
            options=["yes", "no"],
            step={"kind": "sign", "what": "sign the note", "authority": "note"})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask(self.ask([question]),
                           self.context(authority_steps=["merge"]))
        self.assertEqual(caught.exception.code,
                         "ask_signature_not_authority")

    def test_a_security_setting_is_an_owner_ask(self):
        question = self.question(
            text="Change the branch restriction on release/*.",
            options=["do it", "leave it"],
            setting={"name": "branch_restrictions", "security": True,
                     "old": "one approver", "new": "two approvers",
                     "why": "the plan requires it"})
        out = ask.filter_ask(self.ask([question]), self.context())
        self.assertEqual(out["routed"][0]["setting"], "branch_restrictions")
        self.assertEqual(out["routed"][0]["old"], "one approver")
        self.assertIn("Change the branch restriction", out["rendered"])
        self.assertIn("from 'one approver' to 'two approvers'", out["rendered"])

    def test_a_missing_foreign_setting_is_not_an_ask(self):
        question = self.question(
            text="Turn the merge check on.",
            options=["yes", "no"],
            setting={"name": "merge_checks", "missing": True,
                     "reason": "absent"})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask(self.ask([question]), self.context(project="other"))
        self.assertEqual(caught.exception.code, "ask_foreign_setting_missing")
        self.assertIn("merge_checks", caught.exception.detail)
        self.assertIn("absent", caught.exception.detail)

    def test_a_wrongly_marked_owner_action_is_released(self):
        question = self.question(
            text="May the lane merge it?",
            options=["yes", "no"],
            action={"action": "merge", "marked": "owner"})
        out = ask.filter_ask(
            self.ask([question]),
            self.context(authority_actions=[{"action": "merge", "owners": False,
                                             "reason": "the register records "
                                                       "it as the lane's"}]))
        self.assertTrue(out["nothing"])
        self.assertEqual(out["released"][0]["released"], "merge")
        self.assertIn("the lane's", out["released"][0]["reason"])
        self.assertEqual(out["rendered"], "")

    def test_a_measurement_that_answers_by_name_is_not_offered(self):
        question = self.question(
            text="Which grain should the count use?",
            options=["per day", "per week"],
            ruling={"id": "r-1", "text": "the grain is per day",
                    "measurement": {"by_name": True,
                                    "results": {"per day": 3, "per week": 3}}})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask(self.ask([question]), self.context())
        self.assertEqual(caught.exception.code,
                         "ask_measurement_not_discriminating")

    def test_a_blocker_displaces_an_answered_deferred_question(self):
        question = self.question()
        out = ask.filter_ask(
            self.ask([question], blocker={"text": "the store refuses",
                                          "why": "nothing lands"}),
            self.context(answered=[{"question_id": "q-1"}]))
        self.assertTrue(out["rendered"].startswith("BLOCKER:"))
        self.assertNotIn(question["text"], out["rendered"])

    def test_a_done_ask_uses_s6s_body_and_writes_no_second_body(self):
        calls = []

        class FakeDone:
            @staticmethod
            def ask_body(ticket, record, verdict, items):
                calls.append((ticket, record, verdict, items))
                return "DONE ASK for %s (%s)" % (ticket, record)

        out = ask.filter_ask(
            {"kind": "done",
             "done": {"ticket": "T-1", "record": "r" * 64, "verdict": "v",
                      "items": ["a"]}},
            self.context(), done_module=FakeDone)
        self.assertIn("DONE ASK for T-1", out["rendered"])
        self.assertEqual(len(calls), 1)

    def test_a_done_ask_without_s6s_module_is_refused_not_rebuilt(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask({"kind": "done",
                            "done": {"ticket": "T-1", "record": "r" * 64,
                                     "verdict": "v", "items": []}},
                           self.context())
        self.assertEqual(caught.exception.code, "done_unavailable")


class OwnerCommand(unittest.TestCase):
    def command(self, **changes):
        body = {"template": "Get-ChildItem -LiteralPath {drop}",
                "tokens": {"drop": {"value": "C:\\drop",
                                     "source": {"kind": "config",
                                                "key": "drop"}}},
                "owner": {"shell": "powershell", "recorded_at": "now"}}
        body.update(changes)
        return body

    def test_a_cmd_syntax_command_for_a_powershell_owner_is_not_shown(self):
        command = {"template": "set ROW=1 && echo %ROW%", "tokens": {},
                   "owner": {"shell": "powershell"}}
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {}, runner=lambda text: True)
        self.assertEqual(caught.exception.code, "command_cmd_syntax")

    def test_a_typed_unsourced_slug_is_not_shown(self):
        command = self.command(
            template="Get-ChildItem -LiteralPath {drop}\\{slug}",
            tokens={"drop": {"value": "C:\\drop",
                             "source": {"kind": "config", "key": "drop"}},
                    "slug": {"value": "team-a"}})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"drop": "C:\\drop"}},
                              runner=lambda text: True)
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_a_sourced_value_that_differs_from_its_source_is_not_shown(self):
        command = self.command()
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"drop": "C:\\inbox"}},
                              runner=lambda text: True)
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_an_unresolved_placeholder_is_unsourced(self):
        command = self.command(template="Get-ChildItem -LiteralPath {drop}\\{x}")
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"drop": "C:\\drop"}},
                              runner=lambda text: True)
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_a_parse_failure_is_not_shown(self):
        command = self.command()
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"drop": "C:\\drop"}},
                              runner=lambda text: (_ for _ in ()).throw(
                                  ask.AskRefused("owner_command",
                                                 "command_unparsed", "bad")))
        self.assertEqual(caught.exception.code, "command_unparsed")

    def test_the_owner_shell_is_detected_and_recorded(self):
        owner = ask.detect_owner({"PSModulePath": "C:\\Modules"},
                                 recorded_at="2026-12-24T12:00:00")
        self.assertEqual(owner["shell"], "powershell")
        self.assertEqual(owner["recorded_at"], "2026-12-24T12:00:00")
        cmd = ask.detect_owner({"ComSpec": "C:\\cmd.exe"})
        self.assertIn(cmd["shell"], ("cmd", "unknown"))

    def test_the_parse_check_parses_and_runs_nothing(self):
        with tempfile.TemporaryDirectory(prefix="ask-run-") as scratch:
            target = Path(scratch) / "wrote.txt"
            command = {
                "template": "Set-Content -LiteralPath {target} -Value x",
                "tokens": {"target": {"value": str(target),
                                      "source": {"kind": "config",
                                                 "key": "target"}}},
                "owner": {"shell": "powershell"}}
            out = ask.owner_command(command, {"config": {"target": str(target)}})
            self.assertIn("Set-Content", out["rendered"])
            self.assertFalse(target.exists(),
                             "the parse check ran the command")

    def test_a_sourced_command_is_rendered_and_parsed_by_pwsh(self):
        command = self.command()
        out = ask.owner_command(command, {"config": {"drop": "C:\\drop"}})
        self.assertEqual(out["rendered"],
                         "Get-ChildItem -LiteralPath C:\\drop")
        self.assertEqual(out["owner"]["shell"], "powershell")


if __name__ == "__main__":
    unittest.main()
