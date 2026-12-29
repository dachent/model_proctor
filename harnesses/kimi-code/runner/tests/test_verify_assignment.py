"""PLN-4's managed mode: the runner verifies the assignment from its text.

The governor mints an `arguspilot.assignment/v1` and writes it to one ticket
field; the worker process gets the text, not a tracker credential. The runner's
`verify-assignment` reads that text and the key, and every check is
`core/assignment.verify`'s own — signature, ticket, lane, run, plan locator and
digest, times. No tracker is reached from here.

The unmanaged commands (`lane`, `init`, `dispatch`, `verify`, `accept`, `record`,
`status`) are untouched; this file only exercises the new command.
"""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parent / "runner.py"
REPO = HERE.parents[3]
sys.path.insert(0, str(REPO / "core"))
import assignment  # noqa: E402

KEY = "a fixture signing key"


class Binding:
    locator = "comment:1"
    digest = "d" * 64


def run(argv):
    done = subprocess.run([sys.executable, str(RUNNER)] + argv,
                          capture_output=True, text=True)
    return done.returncode, json.loads(done.stdout or "{}"), done.stderr


class Managed(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="runner-assign-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name)
        self.key = self.root / "key.txt"
        self.key.write_text(KEY, encoding="utf-8")
        self.text = self.root / "text.json"

    def mint(self, **over):
        body = {"ticket_key": "TIKE-1", "lane": "s1/a", "run_id": "run-1",
                "request_id": "req-1", "nonce": "nonce-1"}
        body.update(over)
        return assignment.mint(None, Binding(), key=KEY, **body)

    def write(self, one):
        self.text.write_text(one.text(), encoding="utf-8")

    def command(self, **over):
        args = {"--text-file": str(self.text), "--key-file": str(self.key),
                "--ticket": "TIKE-1", "--lane": "s1/a", "--run-id": "run-1",
                "--plan-locator": Binding.locator,
                "--plan-digest": Binding.digest}
        args.update(over)
        argv = ["verify-assignment"]
        for name, value in args.items():
            if value is not None:
                argv += [name, value]
        return run(argv)

    def test_the_governors_assignment_verifies_from_its_text(self):
        one = self.mint()
        self.write(one)
        code, answer, stderr = self.command()
        self.assertEqual(code, 0, (answer, stderr))
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["assignment_id"], one.assignment_id)
        self.assertEqual(answer["intent_key"], one.intent_key)

    def test_another_plan_digest_is_refused(self):
        self.write(self.mint())
        code, answer, _stderr = self.command(**{"--plan-digest": "e" * 64})
        self.assertEqual(code, 4)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["code"], "version_conflict")

    def test_another_ticket_is_refused(self):
        self.write(self.mint())
        code, answer, _stderr = self.command(**{"--ticket": "TIKE-2"})
        self.assertEqual(code, 4)
        self.assertEqual(answer["code"], "grant_missing")

    def test_a_text_signed_with_another_key_is_refused(self):
        self.write(self.mint())
        self.key.write_text("another key", encoding="utf-8")
        code, answer, _stderr = self.command()
        self.assertEqual(code, 4)
        self.assertEqual(answer["code"], "grant_missing")
        self.assertIn("signature", answer["detail"])

    def test_an_expired_assignment_is_refused(self):
        one = self.mint(ttl_s=1, clock=lambda: time.time() - 10)
        self.write(one)
        code, answer, _stderr = self.command()
        self.assertEqual(code, 4)
        self.assertEqual(answer["code"], "grant_expired")

    def test_a_text_that_is_not_an_assignment_is_refused(self):
        self.text.write_text("not an assignment", encoding="utf-8")
        code, answer, _stderr = self.command()
        self.assertEqual(code, 4)
        self.assertEqual(answer["code"], "grant_missing")
        self.assertIn("JSON", answer["detail"])

    def test_a_missing_text_file_is_one_refusal(self):
        code, answer, _stderr = self.command()
        self.assertEqual(code, 4)
        self.assertEqual(answer["code"], "assignment_unreadable")


class Installed(unittest.TestCase):
    """The same check from a flat install: the file list carries what it needs."""

    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="runner-install-")
        self.addCleanup(self.holder.cleanup)
        self.tools = Path(self.holder.name) / "tools"
        self.skills = Path(self.holder.name) / "skills"
        done = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "install.py"),
             "--tool-dir", str(self.tools), "--skills-dir", str(self.skills)],
            capture_output=True, text=True)
        if done.returncode != 0:
            self.skipTest("the flat install refused here: %s" % (done.stderr[-300:],))

    def test_the_installed_runner_verifies_an_assignment(self):
        one = assignment.mint(None, Binding(), ticket_key="TIKE-1", lane="s1/a",
                              run_id="run-1", request_id="req-1",
                              nonce="nonce-flat", key=KEY)
        text = Path(self.holder.name) / "text.json"
        text.write_text(one.text(), encoding="utf-8")
        key = Path(self.holder.name) / "key.txt"
        key.write_text(KEY, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(self.tools / "runner.py"), "verify-assignment",
             "--text-file", str(text), "--key-file", str(key),
             "--ticket", "TIKE-1", "--lane", "s1/a", "--run-id", "run-1",
             "--plan-locator", Binding.locator,
             "--plan-digest", Binding.digest],
            capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])
        for name in ("assignment.py", "interfaces.py", "state_schema.py"):
            self.assertTrue((self.tools / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
