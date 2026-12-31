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


def bare_remote(path, cwd):
    """A bare remote whose HEAD names `main`, as a real remote's HEAD does.

    The reviewed list is read from the commit the remote's DEFAULT branch holds
    (r40); a fresh bare's HEAD names an unborn `master`, which is a remote with
    no default commit at all.
    """
    for args in (["init", "--bare", "--quiet", str(path)],
                 ["--git-dir", str(path), "symbolic-ref", "HEAD",
                  "refs/heads/main"]):
        done = subprocess.run(["git", *args], cwd=str(cwd),
                              capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr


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
        # 70: the named limit wins — a value of ordinary words is free whether
        # or not it is quoted (r67's own words: words are documentation), so
        # the quoted identifier is no hit; a digit makes it a value again.
        self.assertFalse(scan_engine.scan_text("api_key = " + name).findings)
        self.assertFalse(scan_engine.scan_text(
            "api_key = \"" + name + "\"").findings)
        self.assertTrue(scan_engine.scan_text("api_key = " + name + "1").findings)
        word = "authentication_required_here"
        # r38/5: after Bearer nothing is free for being letters only
        self.assertTrue(scan_engine.scan_text("Bearer " + word).findings)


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
        bare_remote(bare, self.tmp)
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
        first = subprocess.run(["git", "push", "--no-verify", "origin",
                                "HEAD:refs/heads/main"], cwd=str(repo),
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        # the pushed commit carries BOTH the fixture and the list that would
        # free it: the base commit has no list, so the fixture is read
        (repo / ".bvh").mkdir()
        line = 'api_key = "%s"' % secret()
        (repo / "fixture.txt").write_text(line + "\n", encoding="utf-8")
        import hashlib
        import re
        span = re.compile(dict(scan_engine.RULES)[
            "provider-key-assignment"]).search(line).group(0)
        entry = {"path": "fixture.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(span.encode()).hexdigest()}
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
        """41: the hook that counts is the harness's own, by its digest — a
        project's copy of the module does not compare its hook with itself."""
        repo = self.project("not-shipped")
        body = hooks_check.record(str(repo))
        self.assertIsNone(body["code"], body)
        self.assertEqual(hooks_check.hook_digest(
            str(repo / ".githooks" / "pre-push")),
            hooks_check.HARNESS_HOOK_SHA256)
        self.assertTrue(hooks_check.hook_is_shipped(str(repo)))
        self.assertIsNotNone(hooks_check.record_problem(str(repo))[0])
        hook_path = repo / ".githooks" / "pre-push"
        hook_path.write_bytes(hook_path.read_bytes() + b"\n")
        self.assertFalse(hooks_check.hook_is_shipped(str(repo)))
        self.assertIsNone(hooks_check.record_problem(str(repo))[0])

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


class R38(unittest.TestCase):
    """The reader's second reading: 22e's plain folder, 22c's helper, 21a's
    empty remote, and the neighbours 4/5/6."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r38-"))
        os.environ["BVH_PATH_STATE"] = str(self.tmp / "state")
        (self.tmp / "state").mkdir()
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot"))

    def git(self, args, cwd, stdin=None):
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                              text=True, input=stdin, timeout=300)

    def env(self):
        env = dict(os.environ)
        here = os.path.dirname(os.path.abspath(sys.executable))
        env["PATH"] = here + os.pathsep + env.get("PATH", "")
        return env

    def project(self, name, hook_text=None):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(REPO_ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        if hook_text is None:
            shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                         repo / ".githooks" / "pre-push")
        else:
            (repo / ".githooks" / "pre-push").write_text(
                hook_text, encoding="utf-8", newline="")
        self.git(["init", "-q", str(repo)], self.tmp)
        self.git(["config", "core.hooksPath", ".githooks"], repo)
        self.git(["config", "user.name", "t"], repo)
        self.git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "the base"], repo)
        bare = self.tmp / ("%s.git" % name)
        bare_remote(bare, self.tmp)
        self.git(["remote", "add", "origin", str(bare)], repo)
        return repo

    def push(self, repo, ref="HEAD:refs/heads/main"):
        return subprocess.run(["git", "push", "origin", ref], cwd=str(repo),
                              capture_output=True, text=True, timeout=300,
                              env=self.env())

    # 22e — a plain folder is a refusal, never a pass
    def test_22e_a_launch_at_a_plain_folder_is_refused(self):
        import launch_gate
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(launch_gate.LaunchRefused) as caught:
            launch_gate._hooks(str(plain), {})
        self.assertEqual(caught.exception.code, "hooks_refused")
        self.assertIn("repo_not_a_repository",
                      " ".join(caught.exception.problems))

    def test_22e_the_cli_refuses_a_plain_folder_with_and_without_repo(self):
        import launch_gate
        plain = self.tmp / "plain-cli"
        plain.mkdir()
        (plain / "versions.lock.json").write_text("{}", encoding="utf-8")
        config = plain / "launch.json"
        config.write_text(json.dumps({"schema": launch_gate.SCHEMA,
                                      "lock": "versions.lock.json",
                                      "credentials": {}, "surfaces": {}}),
                          encoding="utf-8")
        observed = plain / "observed.json"
        observed.write_text("{}", encoding="utf-8")
        # r49: the readings are the function's argument, not a CLI option; the
        # lock refuses first (it is empty), so nothing is measured or started.
        for args in (["--config", str(config),
                      "--repo", str(plain), "--json"],
                     ["--config", str(config),
                      "--json"]):
            done = subprocess.run([sys.executable,
                                   str(REPO_ROOT / "packages" / "arguspilot"
                                       / "launch_gate.py"), *args],
                                  cwd=str(plain), capture_output=True, text=True,
                                  timeout=180)
            self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                             done.stdout + done.stderr)
            self.assertNotIn("Traceback", done.stderr)

    # 41 — only the harness's own hook; the engine it runs is what is proven
    def test_r41_a_foreign_hook_is_refused_and_never_probed(self):
        """Red first: an HONEST delegating hook passed the launch's own probe
        before r41; the plan asks that the required hook is the harness's own."""
        import launch_gate
        hook = ("#!/bin/sh\nexec python core/hooks_check.py --pre-push "
                "--remote \"${1:-}\" --url \"${2:-}\" --repo .\n")
        repo = self.project("foreign", hook_text=hook)
        with self.assertRaises(launch_gate.LaunchRefused) as caught:
            launch_gate._hooks(str(repo), {})
        self.assertEqual(caught.exception.code, "hooks_refused")
        self.assertIn("hook_not_shipped", " ".join(caught.exception.problems))
        # no record was made for a hook the launch does not accept
        self.assertEqual(hooks_check.record_problem(str(repo))[1],
                         "probe_record_missing")

    def test_r41_gutting_any_engine_file_after_the_record_refuses(self):
        """41: hooks_check.py and scan_engine.py are in the fingerprint, so a
        record made before a change does not stand."""
        import launch_gate
        os.environ["PATH"] = self.env()["PATH"]
        for name, body in (("core/hooks_check.py", "import sys\nsys.exit(0)\n"),
                           ("core/scan_engine.py", "RULES = ()\n")):
            repo = self.project("gutted-%s" % (name.split("/")[1][:-3],))
            made = hooks_check.record(str(repo))
            self.assertIsNone(made["code"], made)
            (repo / name).write_text(body, encoding="utf-8", newline="")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate._hooks(str(repo), {})
            self.assertEqual(caught.exception.code, "hooks_refused", name)

    def test_r41_the_harness_a_project_names_is_what_is_proven(self):
        """41: a project with no core/ of its own runs the harness it names; a
        gutted engine there is refused, not passed because the hook is shipped."""
        import launch_gate
        repo = self.project("named")
        shutil.rmtree(repo / "core")
        other = self.tmp / "other-harness"
        shutil.copytree(REPO_ROOT / "core", other / "core")
        (other / "core" / "scan_engine.py").write_text("RULES = ()\n",
                                                       encoding="utf-8",
                                                       newline="")
        self.git(["config", "bvh.harness", str(other)], repo)
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "no engine of its own"], repo)
        os.environ["PATH"] = self.env()["PATH"]
        with self.assertRaises(launch_gate.LaunchRefused) as caught:
            launch_gate._hooks(str(repo), {})
        self.assertEqual(caught.exception.code, "hooks_refused")

    def test_r41_a_hook_whose_engine_is_missing_is_broken_not_a_refusal(self):
        repo = self.project("broken")
        # the hook is the shipped one; its verb crashes and names nothing, so
        # the push fails without the hook's own answer — broken, never a pass
        (repo / "core" / "hooks_check.py").write_text(
            "import sys\nsys.exit(2)\n", encoding="utf-8", newline="")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "a verb that crashes"], repo)
        report = hooks_check.probe(str(repo))
        self.assertEqual(report.code, "probe_hook_broken", report.as_dict())

    # 40 — the digest is written in the module, not read from a file beside it
    def test_r40_the_shipped_hook_is_known_by_a_digest(self):
        path = REPO_ROOT / ".githooks" / "pre-push"
        self.assertEqual(hooks_check.hook_digest(str(path)),
                         hooks_check.HARNESS_HOOK_SHA256,
                         "the constant and .githooks/pre-push disagree")

    def test_r40_a_vendored_project_does_not_prove_its_own_hook(self):
        """Red first: the module read the hook beside itself, so a project that
        carried a copy compared its own hook with itself and the record stood."""
        import launch_gate
        helper = self.tmp / "vendored-helper.py"
        helper.write_text("import sys\nsys.exit(1)\n", encoding="utf-8",
                          newline="")
        repo = self.vendored("vendored")
        hook = ("#!/bin/sh\nexec python " + str(helper).replace("\\", "/")
                + ' "${1:-}" "${2:-}"\n')
        (repo / ".githooks" / "pre-push").write_text(hook, encoding="utf-8",
                                                     newline="")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "a delegating hook of its own"], repo)
        # 41: its own hook is not the harness's, so the launch refuses it by name
        os.environ["PATH"] = self.env()["PATH"]
        with self.assertRaises(launch_gate.LaunchRefused) as caught:
            launch_gate._hooks(str(repo), {})
        self.assertEqual(caught.exception.code, "hooks_refused")
        self.assertIn("hook_not_shipped", " ".join(caught.exception.problems))

    def vendored(self, name):
        """A project carrying its own copy of the module and the hook."""
        repo = self.project(name)
        for part in ("core", ".githooks"):
            target = repo / part
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(REPO_ROOT / part, target)
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "its own copy of the engine"], repo)
        return repo

    # 21a — no list is read from what is being pushed
    def test_21a_the_entry_digests_the_matched_span(self):
        import hashlib
        import re
        key = secret()
        text = 'api_key = "%s"' % (key,)
        pattern = dict(scan_engine.RULES)["provider-key-assignment"]
        matched = re.compile(pattern).search(text).group(0)
        entry = {"path": "fixture.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(matched.encode()).hexdigest()}
        rows = scan_engine.reviewed_entries({"entries": [entry]})
        self.assertFalse(scan_engine.scan_text(
            text, path="fixture.txt", reviewed=rows).findings)
        # the line (with its closing quote) is not the span: it covers nothing
        wrong = dict(entry, digest=hashlib.sha256(
            (text + "\n").encode()).hexdigest())
        self.assertTrue(scan_engine.scan_text(
            text, path="fixture.txt",
            reviewed=scan_engine.reviewed_entries({"entries": [wrong]}))
            .findings)

    def test_21a_an_empty_remote_reads_no_list_and_names_the_way_out(self):
        import hashlib
        import re
        repo = self.project("empty-list")
        line = 'api_key = "%s"' % (secret(),)
        (repo / "fixture.txt").write_text(line + "\n", encoding="utf-8")
        matched = re.compile(
            dict(scan_engine.RULES)["provider-key-assignment"]).search(line)
        entry = {"path": "fixture.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(matched.group(0).encode()).hexdigest()}
        (repo / ".bvh").mkdir()
        (repo / ".bvh" / "scan-reviewed.json").write_text(
            json.dumps({"schema": "bvh.scan-reviewed/1", "entries": [entry]}),
            encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "a fixture and its own allowance"], repo)
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0,
                            "an empty remote allowed the push's own list:\n%s%s"
                            % (done.stdout, done.stderr))
        out = done.stdout + done.stderr
        self.assertIn("no reviewed list was read", out)
        self.assertIn("scan-reviewed.json", out)

    def reviewed_for(self, repo, extra=()):
        """The entries a person would write for this tree, plus one more."""
        import hashlib
        import re
        root = str(repo).replace("\\", "/")
        rows = list(extra)
        for finding in scan_engine.scan_tree(str(repo)).findings:
            path = finding.path.replace("\\", "/")
            if path.startswith(root + "/"):
                path = path[len(root) + 1:]
            lines = Path(finding.path).read_text(encoding="utf-8",
                                                 errors="replace").splitlines()
            line = lines[finding.line - 1] if 0 < finding.line <= len(lines) else ""
            for match in re.compile(dict(scan_engine.RULES)[
                    finding.rule]).finditer(line):
                if match.start() == finding.column - 1:
                    rows.append({"path": scan_engine.reviewed_path(path),
                                 "rule": finding.rule,
                                 "digest": hashlib.sha256(
                                     match.group(0).encode(
                                         "utf-8", "replace")).hexdigest()})
                    break
        return rows

    def seed_remote(self, repo):
        """The base on the remote first, hooks off: the list is then read from
        a commit the remote holds (a first push to an empty remote reads none)."""
        done = subprocess.run(["git", "push", "--no-verify", "origin",
                               "HEAD:refs/heads/main"], cwd=str(repo),
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)

    def write_list(self, repo, rows):
        (repo / ".bvh").mkdir(exist_ok=True)
        (repo / ".bvh" / "scan-reviewed.json").write_text(
            json.dumps({"schema": "bvh.scan-reviewed/1", "entries": rows}),
            encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "the reviewed list"], repo)

    # 4 — the neighbours
    def test_4_headers_ssh2_space_and_paths(self):
        # author/committer/tagger lines are text a push publishes
        self.assertNotEqual(scan_engine.scan_text(
            "author api_key = %s <a@b>" % (secret(),)).rules, [])
        self.assertIn("ssh2-private-key", scan_engine.scan_text(
            "---- BEGIN SSH2 PRIVATE " + "KEY ----").rules)
        self.assertIn("provider-key-assignment", scan_engine.scan_text(
            '{"api_key " : "%s"}' % (secret(),)).rules)
        self.assertEqual(scan_engine.reviewed_path("./a/b.txt"), "a/b.txt")
        self.assertIsNone(scan_engine.reviewed_path("/etc/passwd"))
        self.assertIsNone(scan_engine.reviewed_path("../x"))
        self.assertIsNone(scan_engine.reviewed_path("a/../b"))

    def test_4_a_blob_at_two_paths_is_judged_under_each(self):
        import hashlib
        import re
        line = 'api_key = "%s"' % (secret(),)
        digest = hashlib.sha256(re.compile(dict(scan_engine.RULES)[
            "provider-key-assignment"]).search(line).group(0).encode()
        ).hexdigest()
        entry = {"path": "one.txt", "rule": "provider-key-assignment",
                 "digest": digest}
        # (a) the trough twin: the entry, pushed alone, lands; then one file
        # with the reviewed bytes lands too
        twin = self.project("two-paths-twin")
        self.seed_remote(twin)
        self.write_list(twin, self.reviewed_for(twin, [entry]))
        first = self.push(twin)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        (twin / "one.txt").write_text(line + chr(10), encoding="utf-8")
        self.git(["add", "-A"], twin)
        self.git(["commit", "-qm", "the reviewed file"], twin)
        second = self.push(twin)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        # (b) the same bytes at a second path are judged under that path too
        repo = self.project("two-paths")
        self.seed_remote(repo)
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        landed = self.push(repo)
        self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
        (repo / "one.txt").write_text(line + chr(10), encoding="utf-8")
        (repo / "second.txt").write_text(line + chr(10), encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "one spelling covered, one not"], repo)
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0,
                            "the entry covered another path's spelling: %s%s"
                            % (done.stdout, done.stderr))

    # 5 — 21b narrower
    def test_5_letters_only_is_a_hit_again(self):
        letters = "a" * 22
        self.assertTrue(scan_engine.scan_text("api_key = " + letters).findings)
        self.assertFalse(scan_engine.scan_text(
            "api_key = config_provider_default_key_name").findings)
        self.assertTrue(scan_engine.scan_text(
            "Bearer " + "a" * 26).findings)
        self.assertTrue(scan_engine.scan_text(
            'api_key = "' + letters + '"').findings)
        self.assertTrue(scan_engine.scan_text(
            "api_key = " + letters + "1").findings)


    # r39 — each ref against its own base; r40 — the list has ONE source
    def test_r40_a_letters_only_value_without_an_underscore_is_a_hit(self):
        key = "abcdefghijklmnopqrstuvwx"            # letters only, 24
        for text in ("api_key = %s\n" % (key,),
                     "api_key = %s\n# %s is the value we were given\n"
                     % (key, key),
                     "%s = 1\napi_key = %s\n" % (key, key),
                     "def open(%s):\n    pass\napi_key = %s\n" % (key, key)):
            self.assertTrue(scan_engine.scan_text(text).findings, text)
        # the one arm that frees a value: an underscore reads as a name
        self.assertFalse(scan_engine.scan_text(
            "api_key = config_provider_default_key_name").findings)

    def line_and_entry(self):
        import hashlib
        import re
        line = 'api_key = "%s"' % (secret(),)
        matched = re.compile(
            dict(scan_engine.RULES)["provider-key-assignment"]).search(line)
        entry = {"path": "a.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(matched.group(0).encode()).hexdigest()}
        return line, entry

    def quiet_push(self, repo, ref):
        done = subprocess.run(["git", "push", "--no-verify", "origin", ref],
                              cwd=str(repo), capture_output=True, text=True,
                              timeout=300, env=self.env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def commit_hit(self, repo, line, message):
        (repo / "a.txt").write_text(line + chr(10), encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", message], repo)

    def test_r40_an_entry_on_the_default_branch_counts(self):
        repo = self.project("default-list")
        self.seed_remote(repo)
        line, entry = self.line_and_entry()
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        first = self.push(repo)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.commit_hit(repo, line, "the reviewed spelling")
        done = self.push(repo)
        self.assertEqual(done.returncode, 0,
                         "an entry on the default branch counts:\n%s%s"
                         % (done.stdout, done.stderr))

    def test_r40_a_list_put_on_a_side_branch_does_not_count(self):
        """Red first: the list was read from a commit the remote 'has'."""
        repo = self.project("side-list")
        self.seed_remote(repo)
        line, entry = self.line_and_entry()
        self.git(["checkout", "-q", "-b", "side"], repo)
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        self.quiet_push(repo, "side:refs/heads/side")
        self.git(["checkout", "-q", "-"], repo)
        self.commit_hit(repo, line, "a spelling only the side branch allows")
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0,
                            "a side branch's list allowed the default branch:\n"
                            "%s%s" % (done.stdout, done.stderr))

    def test_r40_a_list_earlier_on_the_same_branch_does_not_count(self):
        """Red first: the ref's own remote sha held the list (r39)."""
        repo = self.project("earlier-list")
        self.seed_remote(repo)
        line, entry = self.line_and_entry()
        self.git(["checkout", "-q", "-b", "feat"], repo)
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        self.quiet_push(repo, "feat:refs/heads/feat")
        self.commit_hit(repo, line, "the spelling that branch allows")
        done = self.push(repo, "feat:refs/heads/feat")
        self.assertNotEqual(done.returncode, 0,
                            "the branch's own earlier list allowed the push:\n"
                            "%s%s" % (done.stdout, done.stderr))

    def test_r40_a_list_in_a_tag_does_not_count(self):
        repo = self.project("tag-list")
        self.seed_remote(repo)
        line, entry = self.line_and_entry()
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        self.git(["tag", "-a", "list-tag", "-m", "the list"], repo)
        self.quiet_push(repo, "refs/tags/list-tag")
        self.commit_hit(repo, line, "a spelling a tag's list allows")
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0,
                            "a tag's list allowed the push:\n%s%s"
                            % (done.stdout, done.stderr))

    def test_r39_a_second_ref_is_walked_against_its_own_base(self):
        import hashlib
        import re
        repo = self.project("two-refs-r39")
        self.seed_remote(repo)
        base = self.git(["rev-parse", "HEAD"], repo).stdout.strip()
        line = 'api_key = "%s"' % (secret(),)
        matched = re.compile(
            dict(scan_engine.RULES)["provider-key-assignment"]).search(line)
        entry = {"path": "a.txt", "rule": "provider-key-assignment",
                 "digest": hashlib.sha256(matched.group(0).encode()).hexdigest()}
        # the list is on the remote's main: the entry covers a.txt only
        self.write_list(repo, self.reviewed_for(repo, [entry]))
        landed = self.push(repo)
        self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
        # two refs in one push; the second brings ONE blob at two paths, one of
        # them covered. Only the first ref's paths were walked before r39.
        self.git(["checkout", "-q", "-b", "two", base], repo)
        for name in ("a.txt", "z.txt"):
            (repo / name).write_text(line + chr(10), encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "the reviewed spelling and another"], repo)
        self.git(["checkout", "-q", "-b", "one", base], repo)
        (repo / "clean.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.git(["add", "-A"], repo)
        self.git(["commit", "-qm", "nothing to see"], repo)
        done = subprocess.run(
            ["git", "push", "origin", "one:refs/heads/one",
             "two:refs/heads/two"], cwd=str(repo), capture_output=True,
            text=True, timeout=300, env=self.env())
        self.assertNotEqual(done.returncode, 0,
                            "the second ref's uncovered path was not read:\n%s%s"
                            % (done.stdout, done.stderr))
        self.assertIn("scan_refused", done.stdout + done.stderr)


class Reviewed(unittest.TestCase):
    """6: every entry covers a hit that exists; none is stale."""

    def test_every_entry_covers_a_hit_that_exists(self):
        import hashlib
        sys.path.insert(0, str(REPO_ROOT / "core"))
        import scan_engine
        document = json.loads((REPO_ROOT / ".bvh" / "scan-reviewed.json")
                              .read_text(encoding="utf-8"))
        rows = scan_engine.reviewed_entries(document)
        self.assertTrue(rows, "the list is empty")
        result = scan_engine.scan_tree(str(REPO_ROOT))
        root = str(REPO_ROOT).replace("\\", "/")
        raw = []
        for one in result.findings:
            path = one.path.replace("\\", "/")
            if path.startswith(root + "/"):
                path = path[len(root) + 1:]
            raw.append((scan_engine.reviewed_path(path), one.rule, one))
        covered = set()
        for path, rule, finding in raw:
            lines = Path(finding.path).read_text(encoding="utf-8",
                                                 errors="replace").splitlines()
            line = lines[finding.line - 1] if 0 < finding.line <= len(lines) else ""
            import re
            pattern = dict(scan_engine.RULES)[rule]
            for match in re.compile(pattern).finditer(line):
                if match.start() == finding.column - 1:
                    digest = hashlib.sha256(
                        match.group(0).encode("utf-8", "replace")).hexdigest()
                    covered.add((scan_engine.reviewed_path(path), rule, digest))
        for entry in rows:
            key = (entry["path"], entry["rule"], entry["digest"])
            self.assertIn(key, covered, "a stale entry: %r" % (key,))


if __name__ == "__main__":
    unittest.main()
