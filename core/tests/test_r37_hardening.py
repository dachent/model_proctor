"""r37's reds: 18, 19, 20a/b/c, 21a/b/c, 22a-e, 23."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "core"))

import hooks_check  # noqa: E402
import scan_engine  # noqa: E402


def secret():
    return "Q7z9-" + "w8Er" * 6


class Shapes(unittest.TestCase):
    """18, 20a, 20b, 20c, 21b: what the engine sees."""

    def test_18_a_closing_quote_or_bracket_is_part_of_the_name(self):
        key = secret()
        for text in ('{"api_key": "%s"}' % key,
                     'cfg["api_key"] = "%s"' % key,
                     "cfg['client_secret'] = '%s'" % key,
                     '{"access_token": "%s"}' % key):
            self.assertIn("provider-key-assignment",
                          scan_engine.scan_text(text).rules, text)

    def test_20a_only_a_whole_token_marker_frees_a_value(self):
        self.assertFalse(scan_engine.scan_text('api_key = "example"').findings)
        self.assertTrue(scan_engine.scan_text(
            'api_key = "example%s"' % ("x1" * 12,)).findings)

    def test_20a_a_reviewed_entry_covers_a_whole_hit(self):
        import hashlib
        import re
        key = secret()
        text = 'api_key = "%s"' % (key,)
        pattern = dict(scan_engine.RULES)["provider-key-assignment"]
        matched = re.compile(pattern).search(text).group(0)
        entry = {"path": "docs/fixture.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(matched.encode()).hexdigest()}
        self.assertTrue(scan_engine.scan_text(text, path="docs/fixture.txt")
                        .findings)
        self.assertFalse(scan_engine.scan_text(
            text, path="docs/fixture.txt",
            reviewed=scan_engine.reviewed_entries({"entries": [entry]}))
            .findings)
        # another digest, or another path, is not covered
        self.assertTrue(scan_engine.scan_text(
            text, path="docs/other.txt",
            reviewed=scan_engine.reviewed_entries({"entries": [entry]}))
            .findings)

    def test_20b_an_environment_pair_is_scanned_by_name_and_value(self):
        hits = scan_engine.scan_env({"API_KEY": secret()})
        self.assertEqual([one["name"] for one in hits], ["API_KEY"])
        self.assertEqual(hits[0]["rule"], "provider-key-assignment")
        self.assertNotIn(secret(), json.dumps(hits), "the value is in the answer")

    def test_20c_a_pgp_private_key_block_is_a_hit(self):
        block = "".join(["-----BEGIN PGP PRIVATE ", "KEY BLOCK-----"])
        self.assertIn("pgp-private-key", scan_engine.scan_text(block).rules)

    def test_21b_an_identifier_value_is_no_hit_and_a_value_is(self):
        # the texts are put together here, so no test file carries the shape
        name = "config_provider_default_key_name"
        self.assertFalse(scan_engine.scan_text("api_key = " + name).findings)
        self.assertTrue(scan_engine.scan_text(
            "api_key = \"" + name + "\"").findings)
        self.assertTrue(scan_engine.scan_text("api_key = " + name + "1").findings)
        word = "authentication_required_here"
        self.assertFalse(scan_engine.scan_text("Bearer " + word).findings)
        self.assertTrue(scan_engine.scan_text("Bearer " + word + "2").findings)


class Push(unittest.TestCase):
    """19, 21a, 23: through real pushes with the shipped hook."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, args, cwd, stdin=None):
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                              text=True, input=stdin, timeout=300)

    def project(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(REPO_ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        self.git(["init", "-q", str(repo)], self.tmp)
        self.git(["config", "core.hooksPath", ".githooks"], repo)
        self.git(["config", "user.name", "t"], repo)
        self.git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "the base"], repo)
        bare = self.tmp / ("%s.git" % name)
        self.git(["init", "--bare", "--quiet", str(bare)], self.tmp)
        self.git(["remote", "add", "origin", str(bare)], repo)
        return repo

    def env(self):
        env = dict(os.environ)
        here = os.path.dirname(os.path.abspath(sys.executable))
        env["PATH"] = here + os.pathsep + env.get("PATH", "")
        return env

    def push(self, repo, ref="HEAD:refs/heads/main"):
        return subprocess.run(["git", "push", "origin", ref], cwd=str(repo),
                              capture_output=True, text=True, timeout=300,
                              env=self.env())

    def test_19_a_secret_in_a_commit_message_is_refused(self):
        repo = self.project("message")
        (repo / "one.txt").write_text("clean\n", encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "config api_key = %s" % secret()], repo)
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("scan_refused", done.stdout + done.stderr)

    def test_19_a_secret_in_a_tag_message_is_refused(self):
        repo = self.project("tag-message")
        self.git(["tag", "-a", "v1", "-m",
                  "release api_key = %s" % secret()], repo)
        done = self.push(repo, "refs/tags/v1")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_21a_a_push_cannot_allow_its_own_secret(self):
        """The reviewed list is read from the commit pushed OVER, not brought."""
        repo = self.project("own-list")
        (repo / "one.txt").write_text("clean\n", encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "clean"], repo)
        first = self.push(repo)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        # the pushed commit carries BOTH the fixture and the list that would
        # free it: the base commit has no list, so the fixture is read
        (repo / ".bvh").mkdir()
        line = 'api_key = "%s"' % secret()
        (repo / "fixture.txt").write_text(line + "\n", encoding="utf-8")
        import hashlib
        entry = {"path": "fixture.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(line.encode()).hexdigest()}
        (repo / ".bvh" / "scan-reviewed.json").write_text(json.dumps(
            {"schema": "bvh.scan-reviewed/1", "entries": [entry]}),
            encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "a fixture and its own allowance"], repo)
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0,
                            "a push allowed its own secret:\n%s%s"
                            % (done.stdout, done.stderr))

    def test_23_a_subdirectory_finds_the_same_hook(self):
        repo = self.project("subdir")
        sub = repo / "deep" / "inside"
        sub.mkdir(parents=True)
        report = hooks_check.check(str(sub), hook="pre-push")
        self.assertIsNone(report.code, report.as_dict())
        self.assertTrue(Path(report.hook_file).is_file())


class Probe(unittest.TestCase):
    """22a-e, 23: the launch's own gate."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-probe-"))
        os.environ["BVH_PATH_STATE"] = str(self.tmp / "state")
        (self.tmp / "state").mkdir()
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def project(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(REPO_ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        git = lambda *a: subprocess.run(["git", *a], cwd=str(repo),
                                        capture_output=True, text=True,
                                        timeout=300)
        git("init", "-q")
        git("config", "core.hooksPath", ".githooks")
        git("config", "user.name", "t")
        git("config", "user.email", "t@e")
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "the base")
        return repo

    def test_22a_the_probe_tests_the_working_tree_s_engine(self):
        repo = self.project("gutted")
        # the working tree's engine is gutted: a real push would pass everything
        (repo / "core" / "hooks_check.py").write_text(
            "import sys\nsys.exit(0)\n", encoding="utf-8", newline="")
        report = hooks_check.probe(str(repo), "pre-push")
        self.assertEqual(report.code, "hook_did_not_refuse", report.as_dict())

    def test_22b_a_changed_harness_changes_the_fingerprint(self):
        repo = self.project("harness")
        before = hooks_check.fingerprint(str(repo))
        subprocess.run(["git", "config", "bvh.harness", str(REPO_ROOT)],
                       cwd=str(repo), check=True, capture_output=True,
                       timeout=120)
        after = hooks_check.fingerprint(str(repo))
        self.assertNotEqual(before, after)

    def test_22c_only_the_shipped_hook_counts(self):
        repo = self.project("not-shipped")
        body = hooks_check.record(str(repo))
        self.assertIsNone(body["code"], body)
        found, _code, _why = hooks_check.record_problem(
            str(repo), shipped=(repo / ".githooks" / "pre-push").read_bytes())
        self.assertIsNotNone(found)
        # a hook that differs by one byte is not the shipped one
        other = (repo / ".githooks" / "pre-push").read_bytes() + b"\n"
        found, code, why = hooks_check.record_problem(str(repo), shipped=other)
        self.assertIsNone(found)
        self.assertEqual(code, "probe_record_stale", why)
        self.assertIn("not the shipped one", why)

    def test_23_the_record_s_hook_name_is_checked(self):
        repo = self.project("hook-name")
        body = hooks_check.record(str(repo))
        self.assertIsNone(body["code"], body)
        target = hooks_check.record_path(repo=repo)
        with open(target, encoding="utf-8") as handle:
            record = json.load(handle)
        record["hook"] = "pre-commit"
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        found, code, why = hooks_check.record_problem(str(repo))
        self.assertIsNone(found)
        self.assertEqual(code, "probe_record_stale", why)
        self.assertIn("pre-commit", why)


class Launch(unittest.TestCase):
    """22e: no repository named is a named refusal."""

    def test_no_repository_named_is_refused(self):
        sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot"))
        import launch_gate
        with self.assertRaises(launch_gate.LaunchRefused) as caught:
            launch_gate._hooks(None, {})
        self.assertEqual(caught.exception.code, "hooks_refused")
        self.assertIn("repo_not_named", " ".join(caught.exception.problems))


if __name__ == "__main__":
    unittest.main()
