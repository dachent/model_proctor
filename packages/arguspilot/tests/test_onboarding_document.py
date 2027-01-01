#!/usr/bin/env python3
"""docs/ONBOARDING.md, run: the commands are taken out of the document itself.

The document is the rulebook, so it is executed rather than read: every command
in it that a project's onboarding needs is extracted from its own text (the
fenced block in section 0, the table rows of sections 1 and 3), its placeholders
are filled from one empty folder, and the commands run in document order against a
project that is **not** this repository:

  * the hook and both settings into the project, then the hook's own check;
  * a clean commit pushed through it, which lands;
  * a commit whose key is assembled at run time pushed through it, which is
    refused and never reaches the remote;
  * the project's config validated and initialized (`init`);
  * a governor release installed and authorized with its **first tick**, with the
    fake family (the document's fixture path), from the checkouts the document
    names;
  * `probes`, `doctor`, the settings preflight over the document's own read-file,
    the conformance suite and the A/B policy check.

What it holds that a reader cannot: the document's install command works with the
flags it shows (`--state-root`, `--project`), the config it writes is the owner's
file beside the releases and not inside the locked one, and there is one store,
`<state-root>/control.db`, as `init` wrote it.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_onboarding_document.py" -v
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (str(_PKG), str(_PKG / "gov"), str(_REPO / "core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

DOC = _REPO / "docs" / "ONBOARDING.md"
CONFIG_SCHEMA = '"bvh.project-config/v1"'
READ_SCHEMA = '"bvh.settings-preflight/v1"'
POLICY = _REPO / "packages" / "arguspilot" / "ab_policy.json"
FAKE_TRACKER = "core/tests/fakes/fake_tracker.py:FakeTracker"


def document():
    return DOC.read_text(encoding="utf-8")


def json_blocks(text):
    return re.findall(r"```json\n(.*?)\n```", text, re.S)


def example(text, schema):
    """The document's own JSON example, by its schema tag."""
    for block in json_blocks(text):
        if schema in block:
            return block
    raise AssertionError("the document shows no %s example" % (schema,))


def commands(text):
    """Every command the document states, in its own order: (where, line).

    A line that continues into a shell pipe (`| Out-File ...`) is not one
    command this test can run as an argument list, so it is skipped: section 5's
    monitor block is a reading, not an onboarding step.
    """
    found = []
    for match in re.finditer(r"```powershell\n(.*?)```", text, re.S):
        for offset, line in enumerate(match.group(1).splitlines()):
            line = line.strip()
            if re.match(r"^(python|arguspilot)\s", line) and " | " not in line:
                found.append((match.start() + offset, "a code block", line))
    for match in re.finditer(r"^\|.*\|$", text, re.M):
        cells = [cell.strip() for cell in match.group(0).strip("|").split("|")]
        for cell in cells:
            for one in re.findall(r"`((?:python|arguspilot) [^`]*)`", cell):
                if " | " in one:
                    continue
                found.append((match.start(),
                              "the row %r" % (cells[0][:60],), one))
    return [(where, line) for _at, where, line in sorted(found)]


def git(*args, cwd):
    return subprocess.run(["git"] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, timeout=600)


class World:
    """One empty folder: a project that is not this repository, a remote, roots."""

    def __init__(self, root):
        self.root = Path(root)
        self.project = self.root / "acme-project"
        self.remote = self.root / "acme-remote.git"
        self.state = self.root / "state"
        self.gov = self.root / "gov"
        self.config = self.project / "acme.json"
        self.read_file = self.root / "read.json"
        self.calls = []

    def build(self):
        self.project.mkdir(parents=True)
        self.state.mkdir()
        self.gov.mkdir()
        git("init", "-q", "--bare", str(self.remote), cwd=self.root).check_returncode()
        git("init", "-q", str(self.project), cwd=self.root).check_returncode()
        git("config", "user.email", "owner@example.test", cwd=self.project)
        git("config", "user.name", "the owner", cwd=self.project)
        git("remote", "add", "origin", str(self.remote), cwd=self.project)
        text = document()
        self.config.write_text(example(text, CONFIG_SCHEMA), encoding="utf-8",
                               newline="\n")
        self.read_file.write_text(example(text, READ_SCHEMA), encoding="utf-8",
                                  newline="\n")
        (self.project / "README.md").write_text("acme widgets\n", encoding="utf-8")
        git("add", "-A", cwd=self.project)
        git("commit", "-qm", "the project's first commit", cwd=self.project)
        return self

    def env(self):
        base = {key: value for key, value in os.environ.items()
                if not key.upper().startswith("GIT_")}
        base["PATH"] = str(Path(sys.executable).parent) + os.pathsep + \
            base.get("PATH", "")
        base["BVH_PATH_GOV"] = str(self.gov)
        base["PYTHONIOENCODING"] = "utf-8"
        base["TEMP"] = str(self.root / "tmp")
        base["TMP"] = str(self.root / "tmp")
        Path(base["TEMP"]).mkdir(exist_ok=True)
        return base

    def fill(self, command):
        """The document's placeholders, filled from this world."""
        replaced = (command
                    .replace("<repo-root>", str(self.project))
                    .replace("<config-file>", str(self.config))
                    .replace("<state-root>", str(self.state))
                    .replace("<gov-root>", str(self.gov))
                    .replace("<policy-file>", str(POLICY))
                    .replace("<read-file>", str(self.read_file))
                    .replace("<name>", "TrackerAdapter")
                    .replace("<path.py:Class>", FAKE_TRACKER))
        if "<revision>" in replaced:
            head = git("rev-parse", "HEAD", cwd=_REPO).stdout.strip()
            replaced = replaced.replace("<revision>", head)
        return replaced

    def argv(self, command):
        replaced = self.fill(command)
        parts = replaced.split()
        if parts[0] == "arguspilot":
            return [sys.executable,
                    str(_REPO / "packages" / "arguspilot" / "console.py"),
                    "--as", "arguspilot"] + parts[1:]
        return [sys.executable] + parts[1:]

    def run(self, command, extra=()):
        argv = self.argv(command) + list(extra)
        done = subprocess.run(argv, cwd=str(_REPO), env=self.env(),
                              capture_output=True, text=True, timeout=1800)
        self.calls.append({"command": command, "argv": argv,
                           "rc": done.returncode,
                           "stdout": done.stdout, "stderr": done.stderr})
        return done

    def close(self):
        shutil.rmtree(str(self.root), ignore_errors=True)


class Onboarding(unittest.TestCase):
    """The document's commands, in its own order, in one empty folder."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="bvh-onboarding-"))
        cls.world = World(cls.root).build()
        cls.ran = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(str(cls.root), ignore_errors=True)

    def find(self, needle):
        for where, line in commands(document()):
            if needle in line:
                return where, line
        self.fail("the document states no command with %r" % (needle,))

    # -- 0. the hook --------------------------------------------------------
    def test_01_the_documents_own_hook_command_and_a_push_through_it(self):
        where, line = self.find("--hooks")
        self.assertIn("<repo-root>", line, "the command names its project")
        done = self.world.run(line)
        body = json.loads(done.stdout)
        self.assertEqual(done.returncode, 0, (where, done.stdout, done.stderr))
        self.assertTrue(body["check"]["ok"], body)
        self.assertEqual(body["settings"]["core.hooksPath"], ".githooks", body)
        self.assertTrue((self.world.project / ".githooks" / "pre-push").is_file())
        # a second run converges: the hook's bytes are the shipped ones, no write
        again = self.world.run(line)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        # a clean commit lands through the hook
        (self.world.project / "notes.txt").write_text("a clean line\n",
                                                       encoding="utf-8")
        git("add", "-A", cwd=self.world.project)
        git("commit", "-qm", "a clean change", cwd=self.world.project)
        clean = git("push", "-q", "origin", "HEAD:refs/heads/main",
                    cwd=self.world.project)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        # a key assembled at run time is refused, and never reaches the remote
        token = secrets.token_hex(18)
        seeded = "api_key = %s\n" % (token,)
        (self.world.project / "leak.txt").write_text(seeded, encoding="utf-8")
        git("add", "-A", cwd=self.world.project)
        git("commit", "-qm", "a seeded change", cwd=self.world.project)
        refused = git("push", "origin", "HEAD:refs/heads/seeded",
                      cwd=self.world.project)
        self.assertNotEqual(refused.returncode, 0,
                            "the seeded push was not refused: %r" % (refused,))
        self.assertIn("refused", refused.stderr.lower(), refused.stderr)
        landed = git("for-each-ref", "--format=%(refname)", cwd=self.world.remote)
        self.assertNotIn("seeded", landed.stdout, landed.stdout)
        self.assertNotIn(token, refused.stdout + refused.stderr,
                         "the hook printed the text it read")

    # -- 1. the config and the store ---------------------------------------
    def test_02_the_documents_config_and_init_commands(self):
        for needle in ("project_config.py --config", "init --state"):
            where, line = self.find(needle)
            done = self.world.run(line)
            if "project_config.py" in line:
                self.assertEqual(done.returncode, 0,
                                 (where, done.stdout, done.stderr))
            else:
                self.assertEqual(done.returncode, 0,
                                 (where, done.stdout, done.stderr))
                body = json.loads(done.stdout)
                self.assertTrue(Path(self.world.state / "init.json").is_file())
                self.assertTrue((self.world.state / "control.db").is_file())
                self.assertTrue(body.get("config_sha256") or
                                body.get("initialized") is True, body)

    # -- 3. the release, the first tick, and what reads it ------------------
    def test_03_the_documents_install_command_installs_and_ticks(self):
        where, line = self.find("--governor-release")
        for flag in ("--gov-root", "--state-root", "--project"):
            self.assertIn(flag, line, "the command omits %s" % (flag,))
        done = self.world.run(line, extra=["--family", "fake"])
        self.assertEqual(done.returncode, 0, (where, done.stdout[-1200:],
                                              done.stderr[-1200:]))
        record = json.loads(done.stdout)
        self.assertEqual(record["state"], "installed", record.get("state"))
        first = record.get("first_tick") or {}
        self.assertTrue(first.get("completed"), first)
        # the config: the file the record names, the owner's, outside the locked
        # release (S4-O38's LED-1 R24: a state root of its own keeps its own
        # configuration, and the release record names the one in force)
        root_config = Path(record["config"])
        self.assertTrue(root_config.is_file(), sorted(
            one.name for one in self.world.gov.iterdir()))
        body = json.loads(root_config.read_text(encoding="utf-8"))
        release = Path(record["folder"])
        self.assertFalse((release / "config.json").is_file(),
                         "the config lies inside the locked release")
        self.assertNotIn(root_config.name,
                         json.loads((release / "release-manifest.json")
                                    .read_text(encoding="utf-8"))["files"],
                         "the release manifest hashes the owner's config")
        # one state root, one store, the words init wrote
        self.assertEqual(body["state"], str(self.world.state), body["state"])
        self.assertEqual(body["db"], str(self.world.state / "control.db"))
        stores = sorted(str(one) for one in self.root.rglob("control.db"))
        self.assertEqual(stores, [str(self.world.state / "control.db")], stores)
        # the first tick's own command names the config that stands outside
        self.assertIn(str(root_config), " ".join(record["task"]["argv"]),
                      record["task"]["argv"])

    def test_04_the_documents_probes_and_doctor_read_one_record(self):
        where, line = self.find("arguspilot probes")
        done = self.world.run(line)
        self.assertEqual(done.returncode, 0, (where, done.stdout, done.stderr))
        body = json.loads(done.stdout)
        self.assertEqual(Path(body["path"]),
                         self.world.state / "probes.json", body["path"])
        self.assertTrue((self.world.state / "probes.json").is_file())
        where, line = self.find("arguspilot doctor")
        doctor = self.world.run(line)
        try:
            report = json.loads(doctor.stdout)
        except ValueError:
            self.fail("%s printed no JSON: stdout %r stderr %r"
                      % (where, doctor.stdout[-400:], doctor.stderr[-800:]))
        rows = {one["name"]: one for one in report["rows"]}
        for channel in ("state", "custody", "gov", "governor_stop"):
            self.assertIn(channel, rows, rows.get("probes"))
            self.assertNotEqual(rows[channel]["state"], "NOT_RECORDED",
                                "the doctor does not read the record probes wrote")

    def test_05_the_documents_input_files_are_what_their_commands_take(self):
        for needle in ("settings_preflight.py --input",
                       "conformance.py --interface", "ab_spec.py --check-policy"):
            where, line = self.find(needle)
            done = self.world.run(line)
            self.assertEqual(done.returncode, 0,
                             (where, line, done.stdout[-800:],
                              done.stderr[-800:]))


class Refusals(unittest.TestCase):
    """A hook the project already has is refused, and nothing is copied first."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="bvh-onboarding-refused-"))
        self.addCleanup(shutil.rmtree, str(self.root), ignore_errors=True)
        self.world = World(self.root).build()

    def go(self, command, extra=()):
        return self.world.run(command, extra=extra)

    def line(self, needle):
        for _where, line in commands(document()):
            if needle in line:
                return line
        raise AssertionError(needle)

    def test_a_hook_the_project_already_has_is_refused_by_name(self):
        own = self.world.project / ".githooks"
        own.mkdir()
        (own / "pre-push").write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        done = self.go(self.line("--hooks"))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "hook_present_other", body)
        self.assertIn("pre-push", body["detail"])
        self.assertEqual((own / "pre-push").read_text(encoding="utf-8"),
                         "#!/bin/sh\necho mine\n")

    def test_a_default_pre_push_hook_is_refused_before_anything_is_written(self):
        hook = self.world.project / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        done = self.go(self.line("--hooks"))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "hook_already_installed")
        self.assertFalse((self.world.project / ".githooks" / "pre-push").is_file())

    def test_a_hooks_path_naming_another_folder_is_refused(self):
        git("config", "core.hooksPath", "their-hooks", cwd=self.world.project)
        done = self.go(self.line("--hooks"))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "hooks_path_in_use", body)
        self.assertIn("their-hooks", body["detail"], body)
        self.assertFalse((self.world.project / ".githooks" / "pre-push").is_file())

    def test_a_missing_project_flag_is_refused_before_the_release_is_copied(self):
        # the document's own command, without --project, for the family the
        # documented command uses: refused by name before the export
        line = self.line("--governor-release").replace(" --project <config-file>", "")
        done = self.go(line)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "argument_missing", body)
        self.assertIn("--project", body["detail"], body)
        self.assertFalse((self.world.gov / "releases").is_dir(),
                         "the release was copied before the argument was checked")


if __name__ == "__main__":
    unittest.main()
