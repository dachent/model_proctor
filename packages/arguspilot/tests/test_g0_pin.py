#!/usr/bin/env python3
"""AUT-2#2: the owner's G0 manifest, pinned by the operator command and held by the gate.

`design/HARNESS_V3_PLAN.md:162` (AUT-2, 4.3 row 18): "the manifest that counts is
the one blob at the repo, ref and commit SHA …; it is pinned in the G0 probe and
S2 reads it again from the host"; 5.1 row 18: "a scope changed after the G0
manifest is not approved". The importers (`Ledger.import_manifest`,
`AuthorityRegister.import_rulings`) had no caller; `scripts/pin_g0.py` is the
operator's command over `gov/g0_pin.py`, and `gov/scope_gate.py` holds a project
whose base holds a manifest while the store holds no pin.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_g0_pin.py" -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gov_kit  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "pin_g0.py"
MANIFEST = "docs/g0/manifest.json"
PYTHON = sys.executable


def text_hash(text):
    return ledger_module.text_hash(text)


def manifest_body():
    """The blob the plan describes: 12 scopes with their hashes and 9 rulings."""
    scopes = []
    files = {}
    for index, scope_id in enumerate(ledger_module.MANIFEST_SCOPE_IDS):
        path = "docs/g0/scopes/%s.md" % scope_id
        text = "the drafted scope %s, as the owner approved it\n" % scope_id
        files[path] = text
        scopes.append({"id": scope_id, "file": path,
                       "sha256": text_hash(text)})
    rulings = {"R%03d" % index: "the owner's ruling %d, verbatim\n" % index
               for index in range(1, 9)}
    defaults = {"D-1": "the owner's default 1, verbatim\n"}
    body = {"schema": "bvh.g0/1", "scopes": scopes, "rulings": rulings,
            "defaults": defaults}
    return body, files


def commit_repo(folder):
    """A real repository holding the manifest and its scope files, one commit."""
    body, files = manifest_body()
    git = gov_kit.real_git()
    env = {"GIT_AUTHOR_NAME": "an invented owner", "GIT_AUTHOR_EMAIL": "o@invalid",
           "GIT_COMMITTER_NAME": "an invented owner",
           "GIT_COMMITTER_EMAIL": "o@invalid"}

    def run(*args):
        done = subprocess.run([git, "-C", str(folder), *args],
                              capture_output=True, text=True, timeout=120,
                              env=dict(os.environ, **env))
        if done.returncode != 0:
            raise AssertionError("git %s: %s" % (" ".join(args), done.stderr))
        return done.stdout.strip()
    run("init", "--quiet")
    for path, text in files.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    (folder / MANIFEST).write_text(json.dumps(body, indent=2) + "\n",
                                   encoding="utf-8", newline="\n")
    run("add", ".")
    run("commit", "--quiet", "-m", "the owner's G0 push")
    return run("rev-parse", "HEAD")


class Pinned(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="g0-pin-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.repo = self.tmp / "checkout"
        self.repo.mkdir()
        self.sha = commit_repo(self.repo)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.db = self.state / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        conn.close()

    def pin(self):
        return subprocess.run(
            [PYTHON, str(SCRIPT), "--state", str(self.state),
             "--repo", "example/owner-project", "--ref", "main",
             "--sha", self.sha, "--root", str(self.repo)],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(self.tmp), env=dict(os.environ, PYTHONIOENCODING="utf-8"))

    def rows(self):
        conn = state_schema.open_control(self.db, create=False)
        try:
            pin = conn.execute("SELECT repo, ref, sha FROM g0_manifest").fetchall()
            scopes = conn.execute("SELECT COUNT(*) FROM g0_scope_hashes").fetchone() \
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='g0_scope_hashes'").fetchone() else None
            rulings = conn.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
            return [tuple(one) for one in pin], scopes, rulings
        finally:
            conn.close()

    def test_the_operator_command_pins_the_manifest_and_its_rulings(self):
        done = self.pin()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = json.loads(done.stdout)
        self.assertTrue(record["ok"], record)
        self.assertEqual(record["pin"]["sha"], self.sha, record)
        self.assertEqual(record["pin"]["repo"], "example/owner-project")
        self.assertEqual(record["pin"]["ref"], "main")
        self.assertEqual(record["rulings"], 9, record)
        pin, scopes, rulings = self.rows()
        self.assertEqual(pin, [("example/owner-project", "main", self.sha)])
        self.assertEqual(rulings, 9)

    def test_a_second_run_imports_nothing_twice(self):
        first = self.pin()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = self.pin()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        pin, _scopes, rulings = self.rows()
        self.assertEqual(len(pin), 1, pin)
        self.assertEqual(rulings, 9)

    def test_a_branch_name_is_not_a_pin(self):
        done = subprocess.run(
            [PYTHON, str(SCRIPT), "--state", str(self.state),
             "--repo", "example/owner-project", "--ref", "main",
             "--sha", "main", "--root", str(self.repo)],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(self.tmp))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("not a 40-hex", done.stdout)


class Held(unittest.TestCase):
    """The real tick: a base that holds the manifest and a store with no pin."""

    def code_host(self, manifest):
        """The real GitHub host over the platform double, its base tree seeded."""
        import hosts
        import platform_double as double
        state = double.platform()
        ref = double.BASE_BRANCH
        if manifest is not None:
            blob = "blob-g0-manifest"
            state.blobs[blob] = json.dumps(manifest).encode("utf-8")
            state.trees["tree-base"][MANIFEST] = blob
        state.branches["main"] = state.branches["main"]
        return (hosts.GitHubHost(double.github(state), double.REPO,
                                 principal=double.APP), ref, double.REPO)

    def setUp(self):
        import selftest_gate
        self.saved_env = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = _token()
        self.addCleanup(self._restore_env, selftest_gate.ENV, self.saved_env)
        self.saved_wt = os.environ.get("BVH_PATH_WT")
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None

    def _restore_env(self, name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
        sys.pycache_prefix = self.saved_prefix
        if getattr(self, "roots", None) is not None:
            self.roots.close()

    def governor(self, manifest):
        import adapters
        import tick
        import jira_adapter
        import jira_double
        self.roots = gov_kit.Roots()
        wt = self.roots.tmp / "wt"
        wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(wt)
        if self.saved_wt is None:
            self.addCleanup(os.environ.pop, "BVH_PATH_WT", None)
        else:
            os.environ["BVH_PATH_WT"] = self.saved_wt if self.saved_wt else str(wt)
        self.roots.migrated_store()
        double = jira_double.JiraHttpDouble(jira_double.condition_world(),
                                            site="acme.atlassian.net")
        tracker = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        host, ref, repo_name = self.code_host(manifest)
        target = {"key": "t-1", "lane": "s4/lane-a", "repo": repo_name,
                  "tracker_ticket": "PROJ-1", "base_ref": ref,
                  "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
                  "selection": {"keys": ["PROJ-1", "PROJ-3"]}}
        project = __import__("copy").deepcopy(gov_kit.PROJECT)
        project["tracker"]["statuses"] = {"workable": ["To Do", "In Progress"],
                                          "done": ["Done"], "held": []}
        project["selection"] = {"keys": ["PROJ-1", "PROJ-3"]}
        gov_kit.GovCase._settings_present(tracker, project, host)
        config = self.roots.config(targets=[target], project=project)
        config["adapters"] = {"family": "kimi-code"}
        return tick.Governor(config, adapters=adapters.Adapters(
            family="g0-probe", tracker=tracker, code_host=host,
            session_host=None))

    def check(self, manifest):
        """The gate's own entry, on the tick's own governor and dispatch target."""
        import scope_gate
        import targets as targets_module
        import tick
        governor = self.governor(manifest)
        target = targets_module.read_all([dict(one) for one in governor.targets])[0]
        report = tick.TickReport(at="2026-12-31T00:00:00Z")
        try:
            answer = scope_gate.check(governor, target, report=report,
                                      at="2026-12-31T00:00:00Z")
        finally:
            governor.close()
        return answer, report

    def test_a_manifest_at_the_base_without_a_pin_holds_the_lane(self):
        body, _files = manifest_body()
        answer, _report = self.check(body)
        self.assertIsNotNone(answer, "the lane was not held")
        self.assertEqual(answer.get("code"), "scope_ruling_missing", answer)
        self.assertEqual(answer.get("state"), "refused")
        self.assertIn("G0 manifest", answer.get("detail") or "")

    def test_no_manifest_goes_on_and_says_so(self):
        answer, report = self.check(None)
        self.assertIsNone(answer, answer)
        named = [one for one in report.dispatch.get("named") or ()
                 if isinstance(one, dict) and one.get("code") == "g0_unpinned"]
        self.assertTrue(named, report.dispatch)


def _token():
    import jira_adapter
    return jira_adapter.selftest_token()


if __name__ == "__main__":
    unittest.main()
