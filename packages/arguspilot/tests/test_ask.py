"""The ask reads its facts from the stores, and the template keeps P3-35."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema  # noqa: E402
import ask  # noqa: E402

RULE = {"id": "owner-rule-1", "rank": 1, "cites": "AUT-7",
        "locator": {"heading": "Rules", "quote": "never merge"},
        "text": "never merge without a recorded verdict",
        "config_key": "merge.verdict", "required_value": ["recorded"],
        "default_source": {"module": "core/x.py", "attr": "X"}}
RULE2 = {"id": "owner-rule-2", "rank": 2, "cites": "AUT-7",
         "locator": {"heading": "Rules", "quote": "notes"},
         "text": "notes are appended to the record, never merged",
         "config_key": "notes.mode", "required_value": ["appended"],
         "default_source": {"module": "core/x.py", "attr": "X"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ask-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.db = self.root / "control.db"
        self.conn = state_schema.open_control(self.db, create=True)
        self.ledger = ledger_module.Ledger(conn=self.conn)
        self.addCleanup(self.conn.close)
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.rules = Path(self.tmp.name) / "rules"
        (self.rules / "docs" / "controls").mkdir(parents=True)
        (self.rules / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "bvh.rules/1", "rules": [RULE, RULE2]}),
            encoding="utf-8")
        self.config_path = Path(self.tmp.name) / "config.json"
        self.write_config()

    def write_config(self, **over):
        body = {"project_id": "harness", "owner_shell": "powershell",
                "owner": {"shell": "powershell", "recorded_at": "now"},
                "settings": {"branch_restrictions": "one approver"},
                "agent_tools": ["run_tests"], "owner_only_steps": ["merge"]}
        body.update(over)
        self.config_path.write_text(json.dumps(body), encoding="utf-8")
        return body

    def stores(self):
        made = ask.stores_context(self.root, self.config_path, self.rules)
        self.addCleanup(made["ledger"].close)
        return made

    def question(self, **over):
        body = {"id": "q-1", "kind": "decision", "text": "Which path?",
                "options": ["the drop folder", "the inbox folder"]}
        body.update(over)
        return body

    def ask(self, questions=None, **over):
        body = {"kind": "question", "questions": questions or [self.question()]}
        body.update(over)
        return body


class Template(Base):
    def test_a_blocker_is_first_and_alone(self):
        out = ask.filter_ask(self.ask(blocker={
            "text": "the store refuses the write", "why": "nothing lands"}),
            self.stores())
        self.assertTrue(out["rendered"].startswith("BLOCKER:"))
        self.assertIn(ask.ALONE, out["rendered"])
        self.assertNotIn("Which path?", out["rendered"])
        self.assertEqual(out["refused"], [])

    def test_a_second_blocker_is_refused(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.filter_ask({"kind": "question",
                            "blockers": [{"text": "one"}],
                            "questions": []}, self.stores())
        self.assertEqual(caught.exception.code, "ask_shape")

    def test_a_blocker_displaces_an_answered_deferred_question(self):
        stores = self.stores()
        ask.record_answer(stores, subject="TIKE-1", text="Which path?")
        out = ask.filter_ask(self.ask(
            [self.question(subject="TIKE-1")],
            blocker={"text": "the store refuses", "why": "nothing lands"}),
            stores)
        self.assertTrue(out["rendered"].startswith("BLOCKER:"))

    def test_shapes_are_one_typed_refusal(self):
        for body in ({"kind": "question", "questions": []},
                     {"kind": "question", "questions": [
                         {"id": "q", "kind": "decision", "text": "t",
                          "options": []}]},
                     {"kind": "question", "questions": [
                         {"id": 7, "kind": "decision", "text": "t",
                          "options": ["o"]}]}):
            with self.assertRaises(ask.AskRefused):
                ask.filter_ask(body, self.stores())


class Filter(Base):
    def test_an_answered_question_is_not_asked_twice(self):
        stores = self.stores()
        ask.record_answer(stores, subject="TIKE-1", text="Which path?")
        out = ask.filter_ask(self.ask([self.question(subject="TIKE-1")]),
                             stores)
        self.assertEqual(out["refused"][0]["code"], "ask_already_answered")
        self.assertTrue(out["nothing"])

    def test_a_reworded_question_about_one_ticket_is_not_answered(self):
        stores = self.stores()
        ask.record_answer(stores, subject="TIKE-1", text="Which path?")
        out = ask.filter_ask(self.ask([self.question(
            id="q-2", subject="TIKE-1", text="Which folder should it read?")]),
            stores)
        self.assertEqual(out["refused"], [])
        self.assertIn("QUESTION q-2", out["rendered"])

    def test_a_ruled_owner_rule_is_never_an_option(self):
        out = ask.filter_ask(self.ask([self.question(
            options=["merge without a recorded verdict"])]), self.stores())
        self.assertEqual(out["refused"][0]["code"], "ask_owner_rule_option")

    def test_a_bare_no_does_not_collide_with_notes(self):
        out = ask.filter_ask(self.ask([self.question(
            text="Should the lane proceed?", options=["yes", "No"])]),
            self.stores())
        self.assertEqual(out["refused"], [])
        self.assertIn("QUESTION q-1", out["rendered"])

    def test_a_step_the_agent_can_do_is_refused(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="step", text="Please run the suite.", options=["yes", "no"],
            step={"what": "run the suite", "tool": "run_tests"})]),
            self.stores())
        self.assertEqual(out["refused"][0]["code"], "ask_agent_can_do")

    def test_a_signature_on_a_non_authority_step_is_refused(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="step", text="Sign the note.", options=["yes", "no"],
            step={"what": "sign the note", "tool": "sign"})]), self.stores())
        self.assertEqual(out["refused"][0]["code"],
                         "ask_signature_not_authority")

    def test_a_security_setting_is_routed_with_old_and_new(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="setting", text="Change the branch restriction.",
            options=["do it", "leave it"],
            setting={"name": "branch_restrictions", "new": "two approvers",
                     "why": "the plan requires it"})]), self.stores())
        self.assertEqual(out["routed"][0]["old"], "one approver")
        self.assertIn("'one approver' -> 'two approvers'",
                      out["rendered"])

    def test_a_foreign_missing_setting_is_not_an_ask(self):
        self.write_config(project_id="other")
        out = ask.filter_ask(self.ask([self.question(
            kind="setting", text="Turn the merge check on.",
            options=["yes", "no"], setting={"name": "merge_checks",
                                            "new": "on", "why": "needed"})]),
            self.stores())
        self.assertEqual(out["refused"][0]["code"],
                         "ask_foreign_setting_missing")
        self.assertIn("merge_checks", out["refused"][0]["detail"])

    def test_one_bad_question_keeps_the_good_one_and_names_it(self):
        out = ask.filter_ask(self.ask([
            self.question(id="q-good"),
            self.question(id="q-bad", kind="step", text="Run it.",
                          options=["yes", "no"],
                          step={"what": "run it", "tool": "run_tests"})]),
            self.stores())
        self.assertIn("QUESTION q-good", out["rendered"])
        self.assertNotIn("REFUSED", out["rendered"])
        self.assertEqual(out["refused"][0]["id"], "q-bad")

    def test_a_question_without_kind_is_refused(self):
        out = ask.filter_ask(self.ask([{"id": "q", "text": "t",
                                        "options": ["a"]}]), self.stores())
        self.assertEqual(out["refused"][0]["code"], "ask_kind_missing")


class Authority(Base):
    def place(self):
        return self.register.place_hold(
            "merge into main", "the owner merges", "github:comment:101",
            [ifc.HoldPredicate("ticket_status", ticket_key="TIKE-1",
                               ticket_state="DONE")])

    def test_a_hold_makes_it_the_owners_and_the_finding_is_recorded(self):
        hold = self.place()
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="May the lane merge it?",
            options=["yes", "no"], action="merge into main", owners=True,
            authority_source="github:comment:101")]), self.stores())
        self.assertEqual(out["refused"], [])
        still = [one for one in self.register.holds() if one.hold_id == hold.hold_id]
        self.assertEqual(still[0].state, "held")
        asks = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='hold' AND "
            "entity_id=? AND payload LIKE '%ask%'", (hold.hold_id,)).fetchone()[0]
        self.assertEqual(asks, 1)

    def test_scene_7_owners_false_is_refused_by_name(self):
        self.place()
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="May the lane merge it?",
            options=["yes", "no"], action="merge into main", owners=False,
            authority_source="github:comment:101")]), self.stores())
        self.assertEqual(out["refused"][0]["code"], "ask_fact_disagrees")
        self.assertIn("owners", out["refused"][0]["detail"])

    def test_an_action_with_no_hold_is_released(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="May the lane code it?",
            options=["yes", "no"], action="code", owners=False)]),
            self.stores())
        self.assertEqual(out["released"][0]["released"], "code")
        self.assertTrue(out["nothing"])


class Measurement(Base):
    def test_an_unreadable_measurement_is_refused_by_name(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="decision", text="Which grain?", options=["day", "week"],
            ruling={"id": "R-missing"})]), self.stores())
        self.assertEqual(out["refused"][0]["code"],
                         "ask_measurement_unreadable")


class OwnerCommand(Base):
    def command(self, **over):
        body = {"template": "Get-ChildItem -LiteralPath {drop}",
                "owner": {"shell": "powershell"},
                "tokens": {"drop": {"value": "C:\\drop",
                                     "source": {"kind": "config",
                                                "key": "drop"}}}}
        body.update(over)
        return body

    def stores_with(self, **config):
        self.write_config(**config)
        return self.stores()

    def test_cmd_syntax_for_a_powershell_owner_is_not_shown(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command({"template": "set ROW=1 && echo %ROW%",
                               "tokens": {}, "owner": {"shell": "powershell"}},
                              {}, runner=lambda text: [])
        self.assertEqual(caught.exception.code, "command_cmd_syntax")

    def test_a_typed_url_in_the_template_is_not_shown(self):
        command = self.command(template="git clone {drop}\\{slug}")
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(
                {'template': "git clone git@example.invalid:org/repo.git",
                 "tokens": {}, "owner": {"shell": "powershell"}}, {},
                token_runner=lambda text: ["git", "clone",
                                           "git@example.invalid:org/repo.git"])
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_an_unsourced_token_is_not_shown(self):
        command = self.command(tokens={"drop": {"value": "C:\\drop"}})
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"drop": "C:\\drop"}},
                              token_runner=lambda text: [])
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_a_pre_rendered_command_is_refused(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command({"rendered": "Get-ChildItem",
                               "owner": {"shell": "powershell"}}, {})
        self.assertEqual(caught.exception.code, "command_unsourced")

    def test_a_sourced_command_parses_and_runs_nothing(self):
        with tempfile.TemporaryDirectory(prefix="ask-run-") as scratch:
            target = Path(scratch) / "wrote.txt"
            command = {"template": "Set-Content -LiteralPath {target} -Value x",
                       "tokens": {"target": {"value": str(target),
                                             "source": {"kind": "config",
                                                        "key": "target"}}},
                       "owner": {"shell": "powershell"}}
            out = ask.owner_command(command, {"config": {"target": str(target)}})
            self.assertIn("Set-Content", out["rendered"])
            self.assertFalse(target.exists())

    def test_the_owner_shell_comes_from_the_config_not_the_environment(self):
        stores = self.stores_with(owner_shell="cmd")
        self.assertEqual(stores["owner_shell"], "cmd")
        self.write_config(owner_shell=None, owner={})
        stores = self.stores()
        self.assertIsNone(stores["owner_shell"])


class Shipped(Base):
    def test_the_cli_filters_against_the_real_store(self):
        with tempfile.TemporaryDirectory(prefix="ask-cli-") as scratch:
            path = Path(scratch) / "ask.json"
            path.write_text(json.dumps(self.ask()), encoding="utf-8")
            done = run_module("ask.py", "filter", "--state", str(self.root),
                              "--ask", str(path), "--config",
                              str(self.config_path), "--repo", str(self.rules))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("QUESTION q-1", json.loads(done.stdout)["rendered"])

    def test_the_cli_refuses_a_missing_store_by_name(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        path = Path(self.tmp.name) / "ask.json"
        path.write_text(json.dumps(self.ask()), encoding="utf-8")
        done = run_module("ask.py", "filter", "--state", str(empty),
                          "--ask", str(path))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "store_unreadable")

    def test_the_check_verb_validates_a_template_without_rendering(self):
        with tempfile.TemporaryDirectory(prefix="ask-cli-") as scratch:
            path = Path(scratch) / "ask.json"
            path.write_text(json.dumps({"kind": "question",
                                        "blockers": [{"text": "x"}]}),
                            encoding="utf-8")
            done = run_module("ask.py", "check", "--ask", str(path))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "ask_shape")

    def test_the_render_verb_is_gone(self):
        done = run_module("ask.py", "render", "--ask", "x")
        self.assertNotEqual(done.returncode, 0)


class Done(Base):
    def test_the_done_body_is_s6s_and_never_a_second_body(self):
        import done_ask

        self.assertTrue(callable(done_ask.ask_body))
        with self.assertRaises(ask.AskRefused) as caught:
            ask.done_body({"ticket": "T-1"})
        self.assertEqual(caught.exception.code, "ask_shape")


if __name__ == "__main__":
    unittest.main()


class RealGovernor(Base):
    def test_the_filter_reads_a_store_a_real_governor_tick_made(self):
        import gov_kit
        import tick

        saved_prefix = sys.pycache_prefix
        saved_env = __import__("os").environ.pop("PYTHONPYCACHEPREFIX", None)
        sys.pycache_prefix = None
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        roots.migrated_store().close()
        governor = tick.Governor(roots.config())
        self.addCleanup(governor.close)
        report = governor.run_tick()
        sys.pycache_prefix = saved_prefix
        if saved_env:
            __import__("os").environ["PYTHONPYCACHEPREFIX"] = saved_env
        self.assertFalse(report.refused)
        stores = ask.stores_context(roots.state, self.config_path, self.rules,
                                    db_path=roots.db)
        self.addCleanup(stores["ledger"].close)
        out = ask.filter_ask(self.ask(), stores)
        self.assertIn("QUESTION q-1", out["rendered"])
        rows = stores["connection"].execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='ask'").fetchone()[0]
        self.assertEqual(rows, 1)


class Review2(Base):
    def test_the_owners_mandate_holds_without_a_hold(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="Move the ticket to Done.",
            options=["yes", "no"], action="move the ticket to done")]),
            self.stores())
        self.assertEqual(out["refused"], [])
        self.assertIn("QUESTION q-1", out["rendered"])

    def test_an_unknown_action_is_refused_never_released(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="Teleport the ticket.",
            options=["yes", "no"], action="teleport")]), self.stores())
        self.assertEqual(out["refused"][0]["code"], "ask_action_unknown")

    def test_a_hold_of_another_scope_owns_nothing(self):
        self.register.place_hold(
            "merge", "unrelated", "github:comment:101",
            [ifc.HoldPredicate("ticket_status", ticket_key="TIKE-1",
                               ticket_state="DONE")])
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="May the lane code it?",
            options=["yes", "no"], action="code")]), self.stores())
        self.assertEqual(out["released"][0]["released"], "code")

    def test_a_verb_under_the_wrong_kind_is_refused_by_kind(self):
        for question, code in (
                (self.question(text="Please run git push for me."),
                 "ask_kind_mismatch"),
                (self.question(text="Shall I merge into main now?"),
                 "ask_kind_mismatch"),
                (self.question(kind="decision", action="code",
                               text="May it code?"), "ask_kind_mismatch")):
            out = ask.filter_ask(self.ask([question]), self.stores())
            self.assertEqual(out["refused"][0]["code"], code, question)

    def test_an_id_alone_is_not_an_answer(self):
        stores = self.stores()
        ask.record_answer(stores, subject="OTHER", text="different words")
        out = ask.filter_ask(self.ask([self.question()]), stores)
        self.assertEqual(out["refused"], [])

    def test_a_repeat_of_an_open_ask_is_a_reminder_not_a_fault(self):
        stores = self.stores()
        first = ask.filter_ask(self.ask(), stores)
        self.assertFalse(first["reminder"])
        second = ask.filter_ask(self.ask(), stores)
        self.assertTrue(second["reminder"])
        self.assertIn("QUESTION q-1", second["rendered"])
        rows = stores["connection"].execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='ask'").fetchone()[0]
        self.assertEqual(rows, 1)

    def test_refused_questions_are_not_in_the_owners_message(self):
        out = ask.filter_ask(self.ask([
            self.question(id="a"),
            self.question(id="b", kind="step", text="Run it.",
                          options=["yes", "no"],
                          step={"what": "run it", "tool": "run_tests"})]),
            self.stores())
        self.assertNotIn("REFUSED", out["rendered"])
        self.assertIn("QUESTION a", out["rendered"])
        self.assertNotIn("QUESTION b", out["rendered"])
        self.assertEqual(out["refused"][0]["id"], "b")

    def test_a_cmd_shell_refuses_a_cmdlet_and_a_typed_option_value(self):
        for command in (
                {"template": "Get-ChildItem {p}",
                 "tokens": {"p": {"value": "C:\drop",
                                  "source": {"kind": "config", "key": "p"}}},
                 "owner": {"shell": "cmd"}},
                {"template": "run --repo=acme-typed/x",
                 "tokens": {}, "owner": {"shell": "cmd"}}):
            with self.assertRaises(ask.AskRefused) as caught:
                ask.owner_command(command,
                                  {"config": {"p": "C:\drop"}})
            self.assertEqual(caught.exception.code, "command_cmd_syntax"
                             if "Get-ChildItem" in command["template"]
                             else "command_unsourced")

    def test_placeholder_values_are_expanded_once(self):
        command = {"template": "echo {outer}",
                   "tokens": {"outer": {"value": "{inner}",
                                        "source": {"kind": "config",
                                                   "key": "outer"}}},
                   "owner": {"shell": "cmd"}}
        with self.assertRaises(ask.AskRefused) as caught:
            ask.owner_command(command, {"config": {"outer": "{inner}"}})
        self.assertEqual(caught.exception.code, "command_unsourced")


class Review3(Base):
    def test_a_common_word_of_a_rule_is_no_contradiction(self):
        rule = "Merge a ticket pull request only after a required review"
        for option in ("Merge", "A", "red", "review"):
            self.assertFalse(ask._contradicts(option, rule), option)
        self.assertTrue(ask._contradicts("only after a required review", rule))

    def test_scene_b_released_only_when_the_action_equals_the_lane_name(self):
        for action in ("review and delete the production database",
                       "force push branch main", "verify and publish the package",
                       "release code to customers",
                       "test the payment with real money"):
            out = ask.filter_ask(self.ask([self.question(
                kind="authority", text="May I go on?", options=["Go", "Wait"],
                action=action)]), self.stores())
            self.assertEqual(out["refused"][0]["code"], "ask_action_unknown",
                             action)
            self.assertFalse(out["released"], action)

    def test_the_lane_action_is_still_released_when_it_equals(self):
        out = ask.filter_ask(self.ask([self.question(
            kind="authority", text="May the lane code it?", options=["yes", "no"],
            action="code")]), self.stores())
        self.assertEqual(out["released"][0]["released"], "code")

    def test_an_answer_answers_one_ask_not_every_question_of_the_ticket(self):
        stores = self.stores()
        first = ask.filter_ask(self.ask([self.question(
            id="done:TIKE-1", kind="authority", subject="TIKE-1",
            text="Mark TIKE-1 done?", action="done")]), stores)
        ask_id = first["recorded"][0]
        ask.record_answer(stores, subject="TIKE-1", text="Mark TIKE-1 done?",
                          ask_id=ask_id)
        again = ask.filter_ask(self.ask([self.question(
            id="done:TIKE-1", kind="authority", subject="TIKE-1",
            text="Mark TIKE-1 done?", action="done")]), stores)
        self.assertEqual(again["refused"][0]["code"], "ask_already_answered")
        other = ask.filter_ask(self.ask([self.question(
            id="storage", subject="TIKE-1", text="Which storage for TIKE-1?")]),
            stores)
        self.assertEqual(other["refused"], [])
        renewed = ask.filter_ask(self.ask([self.question(
            id="done:TIKE-1:new", kind="authority", subject="TIKE-1",
            text="Mark TIKE-1 done for acceptance bbbbbbbbbbbb?",
            action="done")]), stores)
        self.assertEqual(renewed["refused"], [])

    def test_the_same_answer_twice_is_the_same_answer(self):
        stores = self.stores()
        ask.record_answer(stores, subject="TIKE-1", text="jira:comment:17")
        again = ask.record_answer(stores, subject="TIKE-1",
                                  text="jira:comment:17")
        self.assertTrue(again.startswith("answer:"))

    def test_the_request_form_table(self):
        requests = ("Please run git push for me.",
                    "Shall I merge into main now?",
                    "Can you delete the production database?",
                    "May I test the payment with real money?",
                    "Please commit the change.",
                    "Should I publish the package?",
                    "Run the tests now.",
                    "Push the branch.")
        decisions = ("When do we count the pilot as done?",
                     "Which commit message style?",
                     "Do we keep push notifications?",
                     "How many council members per review?",
                     "May the owner edit the plan text by hand?",
                     "What does done mean here?",
                     "Which tests pass today?")
        for text in requests:
            self.assertIsNotNone(ask._text_kind(text), text)
        for text in decisions:
            self.assertIsNone(ask._text_kind(text), text)
