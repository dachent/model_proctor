#!/usr/bin/env python3
"""AUT-8: the owner's command is parse-checked by the real shell, through the CLI.

The identifier rule was asserted on a token list the test handed in
(`token_runner=`), so nothing showed what the *real* parser makes of a template:
a typed path, a quoted path or an option value. This file drives the shipped
command — `python packages/arguspilot/ask.py filter` — in a subprocess, with a
real `control.db`, a real git repository carrying `origin`, and a config that
records the owner's shell. No `token_runner` exists on this path, so the
PowerShell parser in `ask.py` is the one that answers:

  * a command whose identifiers are sourced (the git remote's `origin`, a config
    value) renders, and its parse is the real one;
  * a typed path in the template — bare or quoted — is `command_unsourced`: the
    parser's own token carries it and no source does;
  * a command the owner's shell cannot parse is `command_unparsed`, not shown.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_ask_command_shipped.py" -v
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
if str(REPO / "core") not in sys.path:
    sys.path.insert(0, str(REPO / "core"))
CLI = PKG / "ask.py"
ORIGIN = "https://example.invalid/org/name.git"
FOLDER = "C:/Dev/scratch/ask-target"


def git(*args, cwd):
    done = subprocess.run(["git"] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), done.stderr[-400:]))
    return done.stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        import shutil
        self.tmp = Path(tempfile.mkdtemp(prefix="ask-cmd-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.repo = self.tmp / "checkout"
        self.repo.mkdir()
        git("init", "--quiet", cwd=self.repo)
        git("remote", "add", "origin", ORIGIN, cwd=self.repo)
        import ledger as ledger_module
        store = ledger_module.Ledger.create(self.state / "control.db")
        store.close()
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps({
            "owner_shell": "powershell", "folder": FOLDER,
            # the step questions read these two: what the owner takes, and what
            # the agent's own tools hold (ask.py's `_step_check`)
            "owner_only_steps": ["publish the plan"],
            "agent_tools": ["run_tests"]}),
            encoding="utf-8", newline="\n")

    def ask(self, template, tokens=None, shell="powershell"):
        body = {"kind": "question", "command": {
            "template": template,
            "tokens": tokens if tokens is not None else {
                "origin": {"value": ORIGIN,
                           "source": {"kind": "git_remote", "key": "origin"}},
                "folder": {"value": FOLDER,
                           "source": {"kind": "config", "key": "folder"}}}}}
        path = self.tmp / "ask.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        return path

    def run_cli(self, ask_path):
        done = subprocess.run(
            [sys.executable, str(CLI), "filter", "--state", str(self.state),
             "--ask", str(ask_path), "--config", str(self.config),
             "--repo", str(self.repo)],
            capture_output=True, text=True, timeout=300,
            cwd=str(REPO))
        try:
            answer = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            self.fail("the CLI printed no JSON: %r / %r"
                      % (done.stdout[-400:], done.stderr[-400:]))
        return done.returncode, answer


class Shipped(Base):
    def test_a_sourced_command_parses_and_is_shown(self):
        code, answer = self.run_cli(self.ask("git clone {origin} {folder}"))
        self.assertEqual(code, 0, answer)
        self.assertTrue(answer["ok"], answer)
        self.assertIn(ORIGIN, answer["rendered"])
        self.assertIn(FOLDER, answer["rendered"])
        self.assertNotIn("{", answer["rendered"])

    def test_a_typed_path_in_the_template_is_not_shown(self):
        for typed in (" C:/Dev/scratch/typed-target", " \"C:/Dev/scratch/named\"",
                      " --depth=C:/Dev/scratch/option"):
            code, answer = self.run_cli(
                self.ask("git clone {origin} {folder}" + typed))
            self.assertEqual(code, 1, (typed, answer))
            self.assertEqual(answer["code"], "command_unsourced", (typed, answer))

    def test_a_command_the_owner_shell_cannot_parse_is_not_shown(self):
        code, answer = self.run_cli(self.ask("git clone {origin} {folder} |"))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "command_unparsed", answer)


class Questions(Base):
    """The filter's two other clauses, driven by the shipped CLI (`ask.py filter`)."""

    def question(self, **body):
        row = {"id": "q-1", "kind": "step", "subject": "TIKE-1",
               "text": "The lane waits on a step you take.",
               "options": ["yes", "no"],
               "step": {"what": "sign the note", "tool": "sign"}}
        row.update(body)
        path = self.tmp / "question.json"
        path.write_text(json.dumps({"kind": "question", "questions": [row]}),
                        encoding="utf-8", newline="\n")
        return path

    def test_a_signature_on_a_step_that_is_not_the_owners_is_not_shown(self):
        # the config names the owner's steps, and "sign the note" is not one
        code, answer = self.run_cli(self.question())
        self.assertEqual(code, 0, answer)
        self.assertEqual([one["code"] for one in answer["refused"]],
                         ["ask_signature_not_authority"], answer)
        self.assertEqual(answer["rendered"], "", answer)

    def test_a_cmd_syntax_command_for_a_powershell_owner_is_not_shown(self):
        code, answer = self.run_cli(self.ask(
            "git clone {origin} {folder} && if errorlevel 1 exit"))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "command_cmd_syntax", answer)


if __name__ == "__main__":
    unittest.main()
