#!/usr/bin/env python3
"""CTL-8 part 3: onboarding leaves a target project's own agent files unchanged.

The shipped entry point is `packages/arguspilot/ops.py init` — the onboarding
`docs/ONBOARDING.md` gives the owner, and the same one the mission's `onboard`
state runs. This node gives it a fixture target repository that carries its own
`AGENTS.md`, `CLAUDE.md` and an agent-rule folder with a file in it, onboards it
**from its config only**, and then reads the target twice: every file's sha256
under its path (`.git` aside) is the same, and `git status` is empty. The
onboarding also has to have *done* something — its own record (`init.json`) and
the store it made — so an onboarding that refused early cannot pass here.

Honest limit, and the reason this node is PARTLY: the onboarding writes nothing
in the target, so nothing in it is *refused* there. `core/paths.resolve` refuses
an agent-rule write elsewhere (its own node holds that), but `ops.py init` never
resolves a target path — the property holds by construction, not by a guard on
this path. Cutting a write into `ops.py init` (see the report) goes through
unrefused and turns this node red.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
OPS = REPO / "packages" / "arguspilot" / "ops.py"

PROJECT = {
    "schema": "bvh.project-config/v1",
    "project_id": "sample.target",
    "tracker": {"kind": "jira", "url": "https://tracker.example.test/jira",
                "statuses": {"workable": ["To Do"], "done": ["Closed"],
                             "held": ["Waiting"]}},
    "code": {"host": "github", "repo": "example/target",
             "default_branch": "main", "owner": "owner-account-1"},
    "selection": {"keys": ["PROJ-1"]},
    "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
    "verification": {"trusted_commands": [["python", "-m", "unittest"]]},
    "settings": {"release_refs": []},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                    "publish": {"surfaces": ["comment"]}},
}


def clean_env():
    """This process's environment without the Python cache names."""
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith("PYTHON")}


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder)] + list(args),
                          capture_output=True, text=True, timeout=120,
                          env=clean_env())


def snapshot(folder):
    """{relative path: sha256 of its bytes} for every file, `.git` aside."""
    found = {}
    for path in sorted(Path(folder).rglob("*")):
        if path.is_dir() or ".git" in path.relative_to(folder).parts:
            continue
        body = path.read_bytes()
        found[path.relative_to(folder).as_posix()] = hashlib.sha256(
            body).hexdigest()
    return found


class OnboardingLeavesTheTargetAlone(unittest.TestCase):
    """One fixture target with its own agent files, one shipped onboarding."""

    def target(self, root):
        """A real repository that carries its own agent rules."""
        folder = Path(root) / "target"
        folder.mkdir()
        (folder / "AGENTS.md").write_text(
            "# this project's own agent rules\n\ninvented text\n",
            encoding="utf-8", newline="\n")
        (folder / "CLAUDE.md").write_text(
            "# another host's own rules\n", encoding="utf-8", newline="\n")
        rules = folder / ".agents" / "rules"
        rules.mkdir(parents=True)
        (rules / "one.md").write_text("one invented rule\n", encoding="utf-8")
        (folder / "src").mkdir()
        (folder / "src" / "app.py").write_text("print('invented')\n",
                                               encoding="utf-8")
        for args in (("init", "-q"),
                     ("-c", "user.name=a fixture", "-c",
                      "user.email=fixture@example.invalid", "add", "-A"),
                     ("-c", "user.name=a fixture", "-c",
                      "user.email=fixture@example.invalid", "commit", "-q",
                      "-m", "the target as it stands")):
            done = git(folder, *args)
            self.assertEqual(done.returncode, 0, done.stderr)
        return folder

    def test_a_targets_own_agent_files_are_byte_equal_after_onboarding(self):
        root = Path(tempfile.mkdtemp(prefix="bvh-onboard-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        target = self.target(root)
        before = snapshot(target)
        config = root / "target.json"
        config.write_text(json.dumps(PROJECT, indent=1) + "\n", encoding="utf-8")
        state = root / "state"
        db = root / "control.db"
        done = subprocess.run(
            [sys.executable, str(OPS), "init", "--state", str(state),
             "--config", str(config), "--db", str(db)],
            capture_output=True, text=True, timeout=300, cwd=str(target),
            env=clean_env())
        self.assertEqual(done.returncode, 0, done.stdout[-800:] + done.stderr[-800:])
        record = json.loads((state / "init.json").read_text(encoding="utf-8"))
        self.assertTrue(record.get("initialized"), record)
        self.assertTrue(record.get("config_sha256"), record)
        self.assertTrue(db.is_file(), "the onboarding made no store")
        # the target is what it was: every byte, under every path
        self.assertEqual(snapshot(target), before,
                         "the onboarding changed a file of its target")
        status = git(target, "status", "--porcelain", "--untracked-files=all")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(status.stdout.strip(), "",
                         "the target's git status is not empty: %r"
                         % (status.stdout,))


if __name__ == "__main__":
    unittest.main()
