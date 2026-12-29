#!/usr/bin/env python3
"""gov/worker.py: a script worker launched through `delegate` (S7a P5).

RUN-2 (R23): a brief reaches a worker as a file, never as a command-line
argument, and the child gets an allowlisted environment. The delegate here is a
fixture of the same CLI shape that writes down what it was handed; nothing real
is dispatched, no model is called and no token value is stored.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_worker.py" -v
"""
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import worker  # noqa: E402

BRIEF = ("Do the invented thing.\n"
         "It writes one file and stops.\n")
TOKEN = "EXAMPLE_TOKEN"
SECRET = "invented-value-not-a-secret"

#: A delegate of the same CLI shape: it records what it received, then prints an
#: envelope. It writes only names, lengths and hashes -- never a value.
FAKE = '''\
import hashlib, json, os, sys
from pathlib import Path
argv = sys.argv[1:]
def opt(name):
    return argv[argv.index(name) + 1]
brief = Path(opt("--task-file"))
workspace = Path(opt("--workspace"))
probe = {
    "argv": argv,
    "names": sorted(os.environ),
    "credential_present": bool(os.environ.get("EXAMPLE_TOKEN")),
    "credential_length": len(os.environ.get("EXAMPLE_TOKEN") or ""),
    "unlisted_present": "EXAMPLE_UNLISTED" in os.environ,
    "brief": brief.read_text(encoding="utf-8"),
    "brief_sha": hashlib.sha256(brief.read_bytes()).hexdigest(),
    "started": True,
}
(workspace / "probe.json").write_text(json.dumps(probe), encoding="utf-8")
print(json.dumps({"status": "completed", "child_exit_code": 0}))
'''


class _Case(GovCase):
    def setUp(self):
        super().setUp()
        self.workspace = Path(self.roots.tmp) / "workspace"
        self.workspace.mkdir()
        self.run_dir = Path(self.roots.tmp) / "run"
        self.run_dir.mkdir()
        self.delegate = Path(self.roots.tmp) / "fake_delegate.py"
        self.delegate.write_text(FAKE, encoding="utf-8")
        self.environ = {"SystemRoot": os.environ.get("SystemRoot", "C:/Windows"),
                        "PATH": os.environ.get("PATH", ""),
                        "EXAMPLE_UNLISTED": "an-unlisted-inherited-value"}

    def probe(self):
        path = self.workspace / "probe.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def launch(self, **over):
        body = {"brief": BRIEF, "agent": "substantial-worker",
                "workspace": str(self.workspace), "run_dir": str(self.run_dir),
                "delegate": str(self.delegate), "environ": dict(self.environ),
                "required": (TOKEN,), "injected": {TOKEN: SECRET},
                "timeout": 60}
        body.update(over)
        return worker.launch(**body)


class Launch(_Case):
    """The brief is a file; the environment is an allowlist plus the injection."""

    def test_the_brief_is_a_file_and_the_env_is_allowlisted(self):
        """Red when the brief travels in argv, or the child inherits an
        environment the seat did not name."""
        run = self.launch()
        self.assertEqual(run["state"], "completed", run)
        self.assertEqual(run["status"], "completed")
        probe = self.probe()
        self.assertTrue(probe["started"])
        self.assertNotIn("--task", probe["argv"])
        self.assertIn("--task-file", probe["argv"])
        self.assertEqual(probe["brief"], BRIEF)
        brief_path = Path(probe["argv"][probe["argv"].index("--task-file") + 1])
        self.assertTrue(brief_path.is_file())
        self.assertTrue(str(brief_path).startswith(str(self.run_dir)))
        self.assertEqual(run["brief"]["sha256"],
                         hashlib.sha256(BRIEF.encode("utf-8")).hexdigest())
        self.assertNotIn(BRIEF, " ".join(probe["argv"]),
                         "the brief reached the worker as an argument")

        self.assertFalse(probe["unlisted_present"],
                         "an unreserved inherited variable reached the child")
        self.assertNotIn("EXAMPLE_UNLISTED", run["env_names"])
        self.assertTrue(probe["credential_present"],
                        "the injected credential did not reach the child")
        self.assertEqual(probe["credential_length"], len(SECRET))
        self.assertNotIn(SECRET, json.dumps(run),
                         "the credential value was recorded")


class Inherited(_Case):
    """Ruling 12: a declared credential never arrives by inheritance."""

    def test_an_inherited_credential_never_reaches_the_child(self):
        """Red when the allowlist alone lets an inherited value through: the name
        is declared as a credential and nothing injected it, so it is dropped --
        in any case (`EXAMPLE_TOKEN` vs `example_token`)."""
        environ = dict(self.environ)
        environ["EXAMPLE_TOKEN"] = "a-stale-inherited-value"
        environ["example_token"] = "a-stale-lower-case-value"
        run = self.launch(environ=environ, allowlist=[TOKEN, "example_token"],
                          credentials=[TOKEN], required=(TOKEN,),
                          injected={TOKEN: SECRET})
        probe = self.probe()
        self.assertEqual(probe["credential_length"], len(SECRET),
                         "the child read something other than the injection")
        names = [name.lower() for name in run["env_names"]]
        self.assertEqual(names.count(TOKEN.lower()), 1,
                         "one value for the credential name, the injected one")

    def test_the_base_names_are_matched_without_case(self):
        """Red when the base list is compared case-sensitively: a real Windows
        environment spells SystemRoot, windir, ProgramFiles -- dropping them is
        what stopped a child Python from starting (ruling 13)."""
        environ = {"systemroot": "C:/Windows", "WINDIR": "C:/Windows",
                   "programfiles": "C:/Program Files", "path": "C:/x",
                   "TEMP": "C:/tmp"}
        run = self.launch(environ=environ, injected={TOKEN: SECRET})
        names = {name.lower() for name in run["env_names"]}
        self.assertTrue({"systemroot", "windir", "programfiles", "path",
                         "temp"} <= names, run["env_names"])
        probe = self.probe()
        self.assertIn("systemroot", [name.lower() for name in probe["names"]])


class Refusals(_Case):
    """A launcher that guesses is worse than one that refuses."""

    def test_an_unserved_credential_starts_nothing(self):
        """Red when a leg without its credential is launched anyway."""
        with self.assertRaises(worker.WorkerRefused) as caught:
            self.launch(injected={})
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn(TOKEN, str(caught.exception))
        self.assertFalse((self.workspace / "probe.json").exists(),
                         "the delegate was started for a seat with no credential")

    def test_an_empty_brief_or_a_relative_run_dir_is_refused(self):
        """Red when a blank brief or a relative path is accepted."""
        for bad in ({"brief": "   \n"}, {"run_dir": "a/relative/dir"},
                    {"workspace": "workspace"}):
            with self.assertRaises(worker.WorkerRefused) as caught:
                self.launch(**bad)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING, bad)
        self.assertFalse((self.workspace / "probe.json").exists())


class Real(_Case):
    """Ruling 13: the honest launch, with the real os.environ and stderr kept."""

    def test_the_real_environment_starts_the_real_delegate(self):
        """Red when the child cannot start or its refusal is unreadable: with
        os.environ the real delegate answers one closed status."""
        run = self.launch(environ=None, delegate=None, agent="no-such-seat",
                          credentials=[TOKEN], required=(TOKEN,),
                          injected={TOKEN: SECRET}, timeout=60)
        self.assertIn(run["status"], ("invalid", "refused"), run)
        self.assertEqual(run["state"], "failed", run)
        self.assertIn("systemroot", [name.lower()
                                     for name in run["env_names"]])

    def test_a_silent_child_refusal_carries_its_stderr(self):
        """Red when the reason is thrown away: a child that dies before its
        envelope says why, cut and scrubbed."""
        loud = Path(self.roots.tmp) / "silent_delegate.py"
        loud.write_text("import sys" + chr(10) +
                        "sys.stderr.write('Traceback: no such module' + chr(10))"
                        + chr(10) + "sys.exit(9)" + chr(10), encoding="utf-8")
        with self.assertRaises(worker.WorkerRefused) as caught:
            self.launch(delegate=str(loud), timeout=30)
        self.assertIn("no such module", str(caught.exception))


class Cli(_Case):
    """Ruling 14: `__main__`, and the brief by file only."""

    def test_the_cli_takes_the_brief_as_a_file_and_refuses_the_text(self):
        """Red when the CLI has no `__main__` (it exits 0 doing nothing) or takes
        the brief's text on the command line (RUN-2 R23)."""
        source = (gov_kit.GOV / "worker.py").read_text(encoding="utf-8")
        self.assertIn('if __name__ == "__main__":', source)
        self.assertNotIn('"--brief"', source)
        brief = Path(self.roots.tmp) / "brief.md"
        brief.write_text(BRIEF, encoding="utf-8")
        out = Path(self.roots.tmp) / "cli.json"
        run = subprocess.run(
            [sys.executable, "-X", "utf8", str(gov_kit.GOV / "worker.py"),
             "--brief-file", str(brief), "--agent", "no-such-seat",
             "--workspace", str(self.workspace), "--run-dir", str(self.run_dir)],
            capture_output=True, text=True, timeout=120,
            env=dict(os.environ, EXAMPLE_TOKEN=SECRET))
        self.assertIn(run.returncode, (0, 1, 2), run.stderr[-300:])
        self.assertTrue(run.stdout.strip(), "the CLI printed nothing")
        body = json.loads(run.stdout)
        self.assertIn(body.get("state"), ("refused", "failed", "completed"), body)
        self.assertFalse(out.exists())


class Envelope(_Case):
    """What the delegate reports is checked, never assumed."""

    def test_an_envelope_carrying_a_separator_is_read(self):
        """r45 (1): the delegate's last line is one line at LF only."""
        body = {"status": "completed", "note": "a\u2028b"}
        self.assertEqual(worker.envelope(json.dumps(body, ensure_ascii=False)),
                         body)

    def _delegate(self, body):
        path = Path(self.roots.tmp) / "other_delegate.py"
        path.write_text(body, encoding="utf-8")
        return path

    def test_an_unreadable_envelope_is_not_a_completion(self):
        """Red when a missing or unknown status reads as completed."""
        junk = self._delegate("import sys\nprint('not json at all')\n")
        with self.assertRaises(worker.WorkerRefused) as caught:
            self.launch(delegate=str(junk), timeout=30)
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)

        unknown = self._delegate(
            "import json\nprint(json.dumps({'status': 'shiny'}))\n")
        with self.assertRaises(worker.WorkerRefused) as caught:
            self.launch(delegate=str(unknown), timeout=30)
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn("shiny", str(caught.exception))

        failed = self._delegate(
            "import json, sys\n"
            "print(json.dumps({'status': 'failed', 'child_exit_code': 3}))\n"
            "sys.exit(3)\n")
        run = self.launch(delegate=str(failed), timeout=30)
        self.assertEqual(run["state"], "failed", run)
        self.assertEqual(run["child_exit_code"], 3)


class Shipped(_Case):
    """The real delegate, on the path this launcher builds."""

    def test_the_real_delegate_refuses_before_any_model_call(self):
        """Red when the launcher's argv does not reach the delegate, or the reply
        is read as a completion: the shipped delegate answers one closed status
        and dispatches nothing here (no roster, or no such seat)."""
        run = self.launch(delegate=None, agent="no-such-seat", timeout=60)
        self.assertIn(run["status"],
                      ("invalid", "refused", "internal_error", "failed"), run)
        self.assertEqual(run["state"], "failed", run)
        self.assertNotEqual(run["child_exit_code"], 0)
        self.assertFalse((self.workspace / "probe.json").exists(),
                         "the fake's marker appeared: the fake delegate ran")


class Required(_Case):
    """P6: a required name is one this launch must inject, never one inherited."""

    def test_a_required_name_is_only_satisfied_by_the_injection(self):
        """Red when an inherited value satisfies `required`: whoever forgets
        `credentials=` would hand the child a stale token (review b.py)."""
        environ = dict(self.environ)
        environ[TOKEN] = "a-stale-inherited-value"
        with self.assertRaises(worker.WorkerRefused) as caught:
            self.launch(environ=environ, allowlist=[TOKEN], required=(TOKEN,),
                        injected={}, credentials=())
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn(TOKEN, str(caught.exception))
        self.assertFalse((self.workspace / "probe.json").exists(),
                         "the delegate was started for a required credential "
                         "nobody injected")
        run = self.launch(environ=environ, allowlist=[TOKEN], required=(TOKEN,),
                          injected={TOKEN: SECRET}, credentials=())
        self.assertEqual(run["state"], "completed", run)
        self.assertEqual(self.probe()["credential_length"], len(SECRET))


class Allowlist(GovCase):
    """The worker's base name list, against the delegate's own."""

    def test_the_base_list_covers_the_delegates(self):
        """Red when a name the delegate passes to its child is not passed to the
        delegate: the child would lose a variable it needs to start.

        The governor does not import the delegate (STO-1 R9), so the list is one
        copy here and this test is what keeps it from drifting.
        """
        delegate_dir = (gov_kit.REPO / "harnesses" / "kimi-code" / "delegate")
        if str(delegate_dir) not in sys.path:
            sys.path.insert(0, str(delegate_dir))
        import delegate
        missing = sorted(set(delegate._WINDOWS_BASE_ALLOWLIST)
                         - set(worker.BASE_ALLOWLIST))
        self.assertEqual(missing, [], "the delegate's base names the worker does "
                                      "not pass through")


if __name__ == "__main__":
    unittest.main()
