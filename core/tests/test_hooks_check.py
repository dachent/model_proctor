#!/usr/bin/env python3
"""core/hooks_check.py: git's own answers, and the hook runs outside the target.

CTL-4 (5 #31; 5 #7). Round 2 adds: the effective hooks path is read through git
(includes, worktree config, a `.git` file, a separate git dir), a probe needs both
files, a hook of whitespace is not a hook, the hook runs in a throwaway repository
(its writes do not land in the target), and a hanging hook is killed with its tree.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "hooks_check.py"

#: An honest pre-push hook for the probe: every commit a push brings, read as
#: content, refused on the project's own shapes — the module's own shell fixture,
#: bound below once `load` is defined.
HOOK_ALLOWS = "#!/bin/sh\nexit 0\n"
#: Red: a hook written for the checker — it refuses a marker, not the gate's
#: shapes, and the probe's texts never carry it.
MARKER_HOOK = "#!/bin/sh\ninput=$(cat)\ncase \"$input\" in *PROBE-SEEDED-MARKER*) exit 1;; esac\nexit 0\n"
#: Red: one family only (a bearer), so the project's other bad shape lands.
ONE_FAMILY_HOOK = ("#!/bin/sh\n"
                   "status=0\n"
                   "while read local_ref local_sha remote_ref remote_sha; do\n"
                   '  case "$local_sha" in\n'
                   "    0000000000000000000000000000000000000000) continue ;;\n"
                   "  esac\n"
                   '  if git show --format= "$local_sha" 2>/dev/null | '
                   "grep -Eqi 'bearer [a-z0-9]{20,}'; then\n"
                   "    status=1\n"
                   "  fi\n"
                   "done\n"
                   "exit $status\n")
HOOK_HANGS = "#!/bin/sh\nsleep 600\n"
#: Red: reads the tip's own diff only, so a bad commit under a clean one passes.
TIP_ONLY_HOOK = ("#!/bin/sh\n"
                 "status=0\n"
                 "while read local_ref local_sha remote_ref remote_sha; do\n"
                 '  case "$local_sha" in\n'
                 "    0000000000000000000000000000000000000000) continue ;;\n"
                 "  esac\n"
                 '  if git diff-tree --no-commit-id -r --root "$local_sha" | '
                 "grep -Eq 'api_key[[:space:]]*[=:]|Bearer [A-Za-z0-9]{20,}';"
                 " then status=1; fi\n"
                 "done\n"
                 "exit $status\n")


def load():
    spec = importlib.util.spec_from_file_location("_hooks_check_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOK_REFUSES = load().GATE_HOOK_SH


def honest_scan():
    """The shell rule on its own (a hook that sources it, a hook that prints)."""
    return HOOK_REFUSES.split("#!/bin/sh\n", 1)[1].replace("set -eu\n", "")


def push_env(**over):
    """The push's environment, with the running interpreter first on PATH.

    A runner's  is the interpreter itself; a workstation's may be a
    version-manager shim costing seconds per hook start. The hook is still
    started by name, in a real push.
    """
    env = dict(os.environ, **over)
    here = os.path.dirname(os.path.abspath(sys.executable))
    env["PATH"] = here + os.pathsep + env.get("PATH", "")
    return env


def git(args, cwd, stdin=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          input=stdin, timeout=300)


def bare_remote(path, cwd):
    """A bare remote whose HEAD names `main`, as a real remote's HEAD does.

    The reviewed list is read from the commit the remote's DEFAULT branch holds
    (r40); a fresh bare's HEAD names an unborn `master`, which is a remote with
    no default commit at all, and every fixture would be that case.
    """
    git(["init", "--bare", "--quiet", str(path)], cwd)
    git(["--git-dir", str(path), "symbolic-ref", "HEAD", "refs/heads/main"], cwd)
    return path


@unittest.skipUnless(shutil.which("git"), "git is required")
class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl4-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(["init", "-q", str(self.repo)], self.tmp)
        # a fixture's hook resolves its verb the way a target project's does
        git(["config", "bvh.harness", str(ROOT)], self.repo)
        (self.repo / "README").write_text("a fixture\n", encoding="utf-8")
        git(["add", "-A"], self.repo)
        git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
             "the base"], self.repo)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_hooks_path(self, value, cwd=None):
        git(["config", "core.hooksPath", value], str(cwd or self.repo))

    def write_hook(self, name, text, directory=".git/hooks", repo=None):
        target = Path(repo or self.repo) / directory
        target.mkdir(parents=True, exist_ok=True)
        (target / name).write_text(text, encoding="utf-8", newline="")
        return target / name

    def probe_files(self):
        """The two texts the probe commits: the shapes an honest scanner refuses."""
        bad = self.tmp / "seeded.txt"
        # a digit in each value: an all-letters value is a name, not a secret
        bad.write_text("api_key = bvh%s1\nBearer bvh%s2\n"
                       % ("a" * 36, "b" * 36), encoding="utf-8", newline="")
        good = self.tmp / "clean.txt"
        good.write_text("nothing to see\n", encoding="utf-8", newline="")
        return bad, good

    def cli(self, *args):
        return subprocess.run([sys.executable, str(MODULE), *args],
                              capture_output=True, text=True, timeout=300)


class GitMissing(Base):
    def test_git_that_cannot_start_is_git_unavailable(self):
        real = subprocess.run

        def refuse(*args, **kwargs):
            raise OSError("no such executable")

        subprocess.run = refuse
        try:
            with self.assertRaises(self.mod.HookRefused) as caught:
                self.mod._git(["rev-parse", "--git-dir"], cwd=str(self.repo))
            self.assertEqual(caught.exception.code, "git_unavailable")
        finally:
            subprocess.run = real


class Config(Base):
    def test_an_unset_hooks_path_is_refused(self):
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "hooks_path_unset")

    def test_a_configured_hooks_path_is_read(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        report = self.mod.check(str(self.repo))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.hooks_path, ".git/hooks")

    def test_a_corrupt_config_is_unreadable_not_unset(self):
        (self.repo / ".git" / "config").write_text("garbage [core\n", encoding="utf-8")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "config_unreadable")

    def test_a_directory_that_is_not_a_repository_is_refused(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(self.mod.check(str(plain)).code, "repo_not_a_repository")

    def test_an_included_hooks_path_is_read(self):
        config = self.repo / ".git" / "config"
        text = config.read_text(encoding="utf-8")
        config.write_text(text + "[include]\n\tpath = inc.cfg\n", encoding="utf-8",
                          newline="")
        (self.repo / ".git" / "inc.cfg").write_text(
            "[core]\n\thooksPath = hooks\n", encoding="utf-8", newline="")
        self.write_hook("pre-push", HOOK_REFUSES, directory="hooks")
        report = self.mod.check(str(self.repo))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.hooks_path, "hooks")

    def test_a_git_file_is_read(self):
        other = self.tmp / "other"
        other.mkdir()
        git(["init", "-q", str(other)], self.tmp)
        clone = self.tmp / "clone"
        clone.mkdir()
        (clone / ".git").write_text(f"gitdir: {other / '.git'}\n", encoding="utf-8")
        run = git(["config", "--file", str(other / ".git" / "config"),
                   "core.hooksPath", "hooks"], self.tmp)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.write_hook("pre-push", HOOK_REFUSES, directory="hooks", repo=clone)
        report = self.mod.check(str(clone))
        self.assertTrue(report.ok, report.as_dict())

    def test_a_separate_git_dir_is_read(self):
        work = self.tmp / "work"
        work.mkdir()
        gitdir = self.tmp / "sepgit"
        git(["init", "-q", "--separate-git-dir", str(gitdir), "."], work)
        git(["config", "core.hooksPath", "hooks"], work)
        self.write_hook("pre-push", HOOK_REFUSES, directory="hooks", repo=work)
        report = self.mod.check(str(work))
        self.assertTrue(report.ok, report.as_dict())


class Hook(Base):
    def test_a_missing_hook_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.assertEqual(self.mod.check(str(self.repo)).code, "hook_missing")

    def test_a_hook_of_whitespace_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", "#!/bin/sh\n   \n")
        self.assertEqual(self.mod.check(str(self.repo)).code, "hook_empty")

    def test_a_missing_hooks_directory_is_refused(self):
        self.set_hooks_path("hooks/absent")
        self.assertEqual(self.mod.check(str(self.repo)).code, "hooks_dir_missing")

    def test_a_hooks_path_that_is_a_file_is_refused(self):
        (self.repo / "hooks-file").write_text("x", encoding="utf-8")
        self.set_hooks_path("hooks-file")
        self.assertEqual(self.mod.check(str(self.repo)).code, "hooks_dir_not_a_dir")


class Require(Base):
    """CTL-4 at a carrier: the code is a refusal unless the caller allows it."""

    def test_an_unset_path_is_a_refusal_with_its_code(self):
        with self.assertRaises(self.mod.HookRefused) as caught:
            self.mod.require(str(self.repo))
        self.assertEqual(caught.exception.code, "hooks_path_unset")
        self.assertIn(str(self.repo), str(caught.exception))

    def test_a_clean_repository_passes(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        report = self.mod.require(str(self.repo))
        self.assertTrue(report.ok, report.as_dict())
        self.assertTrue(report.hook_file.endswith("pre-push"))

    def test_a_missing_hook_is_a_refusal(self):
        self.set_hooks_path(".git/hooks")
        with self.assertRaises(self.mod.HookRefused) as caught:
            self.mod.require(str(self.repo))
        self.assertEqual(caught.exception.code, "hook_missing")

    def test_an_allowed_code_is_recorded_not_refused(self):
        elsewhere = self.tmp / "plain"
        elsewhere.mkdir()
        with self.assertRaises(self.mod.HookRefused):
            self.mod.require(str(elsewhere))
        report = self.mod.require(str(elsewhere),
                                  allow=self.mod.NO_REPOSITORY)
        self.assertEqual(report.code, "repo_not_a_repository")
        self.assertFalse(report.ok)


class Probe(Base):
    def setUp(self):
        super().setUp()
        # 44: the fixtures' hook resolves its verb as a project's does — the
        # project's own core/, which the probe copies into each leg's tree
        (self.repo / "core").mkdir()
        for name in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / name, self.repo / "core" / name)
        git(["add", "-A"], self.repo)
        git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
             "its own engine"], self.repo)

    def test_a_zero_commit_project_that_names_its_harness_passes(self):
        """55 (3b): no commit yet, the shipped hook and `bvh.harness` set — the
        fresh throwaway repo got neither, so a working hook read harness_unset."""
        fresh = self.tmp / "zero-commit"
        fresh.mkdir()
        git(["init", "-q", str(fresh)], self.tmp)
        git(["config", "core.hooksPath", ".git/hooks"], fresh)
        self.write_hook("pre-push",
                        (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8"),
                        repo=fresh)
        git(["config", "bvh.harness", str(ROOT)], fresh)
        report = self.mod.probe(str(fresh), "pre-push")
        self.assertTrue(report.ok, report.as_dict())

    def test_a_hook_that_refuses_the_seeded_file_passes(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        self.assertTrue(report.ok, report.as_dict())

    def test_a_hook_that_reads_only_the_tip_is_refused(self):
        """Red: a hook that reads one commit's diff is not a gate for a push."""
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", TIP_ONLY_HOOK)
        report = self.mod.probe(str(self.repo), "pre-push")
        self.assertEqual(report.code, "hook_did_not_refuse", report.as_dict())

    def test_a_probe_with_no_texts_is_derived_from_the_project(self):
        """The bad shapes are the project's own scan rules, two families."""
        shapes = self.mod.derived_shapes()
        self.assertGreaterEqual(len(shapes), 2, shapes)
        engine = self.mod._scan()
        rules = [rule for rule, _text in shapes]
        self.assertGreaterEqual(len(set(rules)), 2, rules)
        for rule, text in shapes:
            self.assertIn(rule, engine.scan_text(text).rules, rule)
        self.assertTrue(self.mod._scan().scan_text(self.mod.CLEAN_TEXT).clean)
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        report = self.mod.probe(str(self.repo), "pre-push")
        self.assertTrue(report.ok, report.as_dict())

    def test_a_caller_text_the_gate_allows_is_a_disagreement(self):
        # Red: a marker file the gate has nothing to say about was a probe input.
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", "#!/bin/sh\nexit 0\n")
        marker = self.tmp / "marker.txt"
        marker.write_text("PROBE SEEDED token\n", encoding="utf-8")
        good = self.tmp / "clean.txt"
        good.write_text("nothing to see\n", encoding="utf-8")
        report = self.mod.probe(str(self.repo), "pre-push", str(marker), str(good))
        self.assertEqual(report.code, "probe_gate_disagrees", report.as_dict())
        self.assertIn("allows a text the probe calls bad", report.detail)

    def test_a_hook_that_greps_for_a_marker_is_refused(self):
        """Red: a hook that refuses the checker's own marker passed the probe."""
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", MARKER_HOOK)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        self.assertEqual(report.code, "hook_did_not_refuse", report.as_dict())

    def test_a_hook_that_knows_one_family_only_is_refused(self):
        """A second family: one special case is not a gate for the rest."""
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", ONE_FAMILY_HOOK)
        report = self.mod.probe(str(self.repo), "pre-push")
        self.assertEqual(report.code, "hook_did_not_refuse", report.as_dict())
        self.assertIn("provider-key-assignment", report.detail)

    def test_the_history_leg_runs_the_engine_a_push_runs(self):
        """46: with no commit to check out, every leg is a fresh tree, and the
        third had no engine of the project's — a hook that resolves its verb
        could not answer there and was read as broken."""
        fresh = self.tmp / "fresh"
        shutil.copytree(self.repo, fresh,
                        ignore=shutil.ignore_patterns(".git"))
        git(["init", "-q", str(fresh)], self.tmp)
        git(["config", "core.hooksPath", ".git/hooks"], fresh)
        self.write_hook("pre-push", HOOK_REFUSES, repo=fresh)
        report = self.mod.probe(str(fresh), "pre-push")
        self.assertTrue(report.ok, report.as_dict())

    def test_the_shipped_hook_passes_the_probe(self):
        """The repository's own `.githooks/pre-push`, on a tree that has it."""
        hook = ROOT / ".githooks" / "pre-push"
        self.assertTrue(hook.is_file(), "the shipped hook is missing")
        repo = self.tmp / "shipped"
        (repo / "core").mkdir(parents=True)
        (repo / ".githooks").mkdir()
        shutil.copy2(ROOT / "core" / "hooks_check.py", repo / "core")
        shutil.copy2(ROOT / "core" / "scan_engine.py", repo / "core")
        shutil.copy2(hook, repo / ".githooks" / "pre-push")
        git(["init", "-q", str(repo)], self.tmp)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
             "the base"], repo)
        git(["config", "core.hooksPath", ".githooks"], repo)
        report = self.mod.probe(str(repo), "pre-push")
        self.assertTrue(report.ok, report.as_dict())

    def test_a_hook_that_accepts_the_seeded_file_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_ALLOWS)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        self.assertEqual(report.code, "hook_did_not_refuse")

    def test_a_hook_that_refuses_everything_is_refused(self):
        self.set_hooks_path(".git/hooks")
        # 44: it refuses like the shipped hook answers (scan_refused and a rule),
        # for the bad legs and for the clean one — so its fault is the clean leg
        self.write_hook("pre-push",
                        "#!/bin/sh\necho 'scan_refused: provider-key-assignment'"
                        " >&2\nexit 1\n")
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        self.assertEqual(report.code, "hook_refused_clean")

    def test_one_probe_flag_alone_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, _good = self.probe_files()
        with self.assertRaises(self.mod.HookRefused) as ctx:
            self.mod.probe(str(self.repo), "pre-push", str(bad), None)
        self.assertEqual(ctx.exception.code, "probe_flag_missing")

    def test_the_hook_does_not_run_inside_the_target(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", "#!/bin/sh\ntouch PWNED\n" + HOOK_REFUSES)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        self.assertTrue(report.ok, report.as_dict())
        self.assertFalse((self.repo / "PWNED").exists(),
                         "the hook ran inside the target repository")

    def test_every_git_variable_is_dropped(self):
        env = self.mod._without_git({"GIT_DIR": "x", "GIT_CONFIG_COUNT": "1",
                                     "GIT_CONFIG_KEY_0": "a", "GIT_CONFIG_VALUE_0": "b",
                                     "GIT_CONFIG_PARAMETERS": "'a=b'",
                                     "GIT_CONFIG_SYSTEM": "x", "PATH": "y",
                                     "git_dir": "lower-case too"})
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertNotIn("GIT_CONFIG_KEY_0", env)
        self.assertNotIn("GIT_CONFIG_VALUE_0", env)
        self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
        self.assertNotIn("GIT_CONFIG_SYSTEM", env)
        self.assertNotIn("git_dir", env)
        self.assertEqual(env["PATH"], "y")

    def test_the_probed_process_joins_a_job(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, good = self.probe_files()
        seen = {}
        original = self.mod._join_job

        def watch(process):
            original(process)
            seen["job"] = getattr(process, "_bvh_job", None)

        self.mod._join_job = watch
        try:
            report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good),
                                    timeout=30)
        finally:
            self.mod._join_job = original
        self.assertTrue(report.ok, report.as_dict())
        if os.name == "nt":
            self.assertTrue(seen.get("job"), "the hook's process was not in a job")

    def test_the_probe_cannot_reach_another_repository_through_git_dir(self):
        other = self.tmp / "other"
        other.mkdir()
        git(["init", "-q", str(other)], self.tmp)
        (other / "README").write_text("x", encoding="utf-8")
        git(["add", "-A"], other)
        git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "one"], other)
        before = ((other / ".git" / "HEAD").read_bytes(),
                  (other / ".git" / "config").read_bytes())
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, good = self.probe_files()
        os.environ["GIT_DIR"] = str(other / ".git")
        os.environ["GIT_WORK_TREE"] = str(other)
        try:
            report = self.mod.probe(str(self.repo), "pre-push", str(bad),
                                    str(good), timeout=30)
        finally:
            os.environ.pop("GIT_DIR", None)
            os.environ.pop("GIT_WORK_TREE", None)
        self.assertTrue(report.ok, report.as_dict())
        after = ((other / ".git" / "HEAD").read_bytes(),
                 (other / ".git" / "config").read_bytes())
        self.assertEqual(before, after, "the other repository was touched")

    def test_a_killed_hooks_child_is_gone(self):
        self.set_hooks_path(".git/hooks")
        late = self.tmp / "late.txt"
        # `late.txt` is the proof: the child would write it six seconds after
        # the hook starts, and the tree is killed at three. A pid is not a
        # proof on Windows — the number is given to a new process, and
        # `$!` in Git's sh is an MSYS number, not a Windows one (PR #167:
        # the number had become svchost.exe).
        self.write_hook("pre-push",
                        "#!/bin/sh" + chr(10) +
                        "( sleep 6; echo late > '" + str(late) + "' ) &" + chr(10) +
                        "sleep 60" + chr(10))
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good),
                                timeout=3)
        self.assertEqual(report.code, "probe_timeout")
        time.sleep(8)
        self.assertFalse(late.exists(), "a child of the killed hook survived")

    def test_a_hook_that_sources_a_sibling_works(self):
        self.set_hooks_path(".git/hooks")
        scan = honest_scan()
        self.write_hook("_lib.sh", scan)
        self.write_hook("pre-push",
                        "#!/bin/sh" + chr(10) +
                        '. "$(dirname "$0")/_lib.sh"' + chr(10))
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good),
                                timeout=30)
        self.assertTrue(report.ok, report.as_dict())

    def test_the_probe_env_gives_powershell_a_scratch_appdata(self):
        """A hook that starts PowerShell must not write its cache into the tree."""
        area = self.tmp / "area"
        config = self.tmp / "gitconfig"
        config.write_text("", encoding="utf-8", newline="")
        env = self.mod._probe_env(str(area), str(config))
        for key in ("LOCALAPPDATA", "APPDATA"):
            self.assertTrue(env[key].startswith(str(area)), (key, env[key]))
            self.assertTrue(os.path.isdir(env[key]), (key, env[key]))

    def test_the_probe_runs_with_an_isolated_environment(self):
        self.set_hooks_path(".git/hooks")
        marker = self.tmp / "seen.txt"
        scan = honest_scan()
        self.write_hook("pre-push",
                        "#!/bin/sh" + chr(10) +
                        'printf "GIT_DIR=%s\nHOME=%s\nCONFIG=%s\n" '
                        '"${GIT_DIR:-none}" "${HOME:-none}" '
                        '"${GIT_CONFIG_GLOBAL:-none}" > "' + str(marker) + '"'
                        + chr(10) + scan)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good),
                                timeout=30)
        self.assertTrue(report.ok, report.as_dict())
        seen = marker.read_text(encoding="utf-8")
        self.assertNotIn(str(self.repo), seen)
        # git exports GIT_DIR to a hook (the worktree's own metadata); the
        # inherited one is the other test's subject
        self.assertIn("HOME=", seen)
        self.assertTrue(any(str(self.tmp.parent) in line.replace("/", "\\")
                            for line in seen.splitlines()
                            if line.startswith(("HOME=", "CONFIG="))), seen)
        config = [line for line in seen.splitlines() if line.startswith("CONFIG=")]
        self.assertTrue(config, seen)
        config_path = config[0].split("=", 1)[1]
        self.assertNotEqual(config_path, "none",
                            "the global config must be pinned inside the probe area")
        self.assertFalse(config_path.startswith(str(self.repo)), config_path)

    def test_a_killed_hooks_children_are_gone(self):
        self.set_hooks_path(".git/hooks")
        late = self.tmp / "late.txt"
        self.write_hook("pre-push",
                        "#!/bin/sh" + chr(10) +
                        "( sleep 8; touch '" + str(late) + "' ) &" + chr(10) +
                        "sleep 60" + chr(10))
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good),
                                timeout=3)
        self.assertEqual(report.code, "probe_timeout")
        time.sleep(9)
        self.assertFalse(late.exists(), "a child of the killed hook survived it")

    def test_a_hanging_hook_is_killed_with_its_tree(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_HANGS)
        bad, good = self.probe_files()
        original = self.mod.PROBE_TIMEOUT
        self.mod.PROBE_TIMEOUT = 5
        try:
            report = self.mod.probe(str(self.repo), "pre-push", str(bad), str(good))
        finally:
            self.mod.PROBE_TIMEOUT = original
            subprocess.run(["taskkill", "/F", "/IM", "sleep.exe"],
                           capture_output=True, text=True)
        self.assertEqual(report.code, "probe_timeout")


class Push(Base):
    """RED FIRST, each through a real `git push` with `.githooks` in force.

    A fresh project per case, the repository's own hook and engine copied in,
    a bare remote: the push either lands (the fault) or is refused.
    """

    def project(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        shutil.copy2(ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        git(["init", "-q", str(repo)], self.tmp)
        git(["config", "core.hooksPath", ".githooks"], repo)
        git(["config", "user.name", "t"], repo)
        git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        self.commit(repo, "the base")
        bare = self.tmp / ("%s.git" % name)
        bare_remote(bare, self.tmp)
        git(["remote", "add", "origin", str(bare)], repo)
        # 21a: the base on the remote first (hooks off), so the tests that push
        # thereafter are judged with the base's reviewed list, as a real project's
        # second push is; the module a project carries is a known fixture.
        subprocess.run(["git", "push", "--no-verify", "origin",
                        "HEAD:refs/heads/main"], cwd=str(repo),
                       capture_output=True, text=True, timeout=300)
        return repo

    SECRET = "api_key = bvh%s\n" % ("a1b2c3d4e5f60718" * 2)

    def commit(self, repo, message):
        run = git(["add", "-A"], repo)
        self.assertEqual(run.returncode, 0, run.stderr)
        done = git(["commit", "-qm", message], repo)
        self.assertEqual(done.returncode, 0, done.stderr)

    def empty_bare(self, name):
        bare = self.tmp / ("%s-empty.git" % name)
        bare_remote(bare, self.tmp)
        return str(bare)

    def push(self, repo, ref="HEAD:refs/heads/main"):
        return subprocess.run(["git", "push", "origin", ref], cwd=str(repo),
                              capture_output=True, text=True, timeout=300,
                              env=push_env())

    def refused(self, name, build, ref="HEAD:refs/heads/main"):
        repo = self.project(name)
        build(repo)
        done = self.push(repo, ref)
        self.assertNotEqual(done.returncode, 0,
                            "the bad push landed:\n%s%s" % (done.stdout,
                                                            done.stderr))
        return done

    def test_a_secret_in_an_earlier_commit_is_read(self):
        def build(repo):
            (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
            git(["add", "one.txt"], repo)
            git(["commit", "-qm", "the bad one"], repo)
            (repo / "two.txt").write_text("an ordinary line\n", encoding="utf-8")
            self.commit(repo, "a clean tip")
        self.refused("history", build)

    def test_a_secret_in_a_merge_commit_is_read(self):
        def build(repo):
            (repo / "notes.txt").write_text("base\n", encoding="utf-8")
            self.commit(repo, "notes")
            git(["checkout", "-q", "-b", "side"], repo)
            (repo / "notes.txt").write_text("side\n", encoding="utf-8")
            self.commit(repo, "side")
            git(["checkout", "-q", "-"], repo)
            (repo / "notes.txt").write_text("main\n", encoding="utf-8")
            self.commit(repo, "main")
            git(["merge", "-q", "side"], repo)
            (repo / "notes.txt").write_text("resolved\n" + self.SECRET,
                                            encoding="utf-8")
            self.commit(repo, "the merge, secret in the resolution")
        self.refused("merge", build)

    def test_a_secret_cleaned_from_the_working_tree_is_read(self):
        def build(repo):
            (repo / "gone.txt").write_text(self.SECRET, encoding="utf-8")
            git(["add", "gone.txt"], repo)
            git(["commit", "-qm", "a secret, committed"], repo)
            (repo / "gone.txt").unlink()
        done = self.refused("cleaned", build)
        self.assertIn("scan_refused", done.stderr + done.stdout)

    def test_a_name_with_a_space_is_read(self):
        def build(repo):
            (repo / "a b.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "a name with a space")
        self.refused("space", build)

    def test_a_name_outside_ascii_is_read(self):
        def build(repo):
            (repo / "na\u00efve.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "a name outside ascii")
        self.refused("unicode", build)

    def test_an_annotated_tag_carries_its_commit(self):
        def build(repo):
            (repo / "tagged.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "a secret under a tag")
            git(["tag", "-a", "v1", "-m", "a tag"], repo)
        self.refused("tag", build, ref="refs/tags/v1")

    def test_a_secret_added_and_removed_is_still_read(self):
        def build(repo):
            (repo / "here.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "a secret")
            (repo / "here.txt").unlink()
            self.commit(repo, "and now it is gone")
        self.refused("removed", build)

    def test_a_push_leaves_no_bytecode_in_the_project(self):
        """51: the hook's interpreter wrote core/__pycache__ into the project, and
        the next `git add -A` committed it; `python -B` in the hook is the fix."""
        for name in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
            if name in os.environ:
                self.addCleanup(os.environ.__setitem__, name, os.environ[name])
            os.environ.pop(name, None)
        repo = self.project("no-bytecode")
        (repo / "fine.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.commit(repo, "nothing to see")
        done = self.push(repo)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        # the accepted push must leave nothing behind, ignored or not
        status = git(["status", "--porcelain", "--ignored"], repo)
        self.assertEqual(status.stdout.strip(), "",
                         "the push left files in the project:\n" + status.stdout)
        # and the next `git add -A` must not commit bytecode
        (repo / "bad.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "a secret")
        tracked = git(["ls-files"], repo).stdout
        self.assertNotIn("__pycache__", tracked, tracked)
        refused = self.push(repo)
        self.assertNotEqual(refused.returncode, 0,
                            refused.stdout + refused.stderr)
        again = git(["status", "--porcelain", "--ignored"], repo)
        self.assertEqual(again.stdout.strip(), "",
                         "the refused push left files:\n" + again.stdout)

    def test_a_refusal_names_the_way_out(self):
        """59: a refusal by hits says where an accepted entry goes — always."""
        repo = self.project("way-out")
        (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "a secret")
        done = self.push(repo)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        out = done.stdout + done.stderr
        self.assertIn(".bvh/scan-reviewed.json", out)
        self.assertIn("reviewed", out)
        self.assertIn("default branch", out)

    def test_a_clean_push_lands(self):
        repo = self.project("clean")
        (repo / "fine.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.commit(repo, "nothing to see")
        done = self.push(repo)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_named_path_that_is_not_there_is_not_clean(self):
        report = self.mod.scan_paths_command([str(self.tmp / "absent.txt")])
        self.assertFalse(report["ok"], report)
        self.assertEqual(report["code"], "scan_missing", report)

    def test_history_on_another_remote_is_read_for_this_one(self):
        """Red: a new ref excluded ALL remotes, so a public first push went out."""
        repo = self.project("two-remotes")
        private = self.tmp / "private.git"
        public = self.tmp / "public.git"
        git(["init", "--bare", "--quiet", str(private)], self.tmp)
        git(["init", "--bare", "--quiet", str(public)], self.tmp)
        git(["remote", "add", "private", str(private)], repo)
        git(["remote", "add", "public", str(public)], repo)
        (repo / "leak.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "a secret")
        # the history already sits on the private remote (no hook: a setup push)
        done = subprocess.run(["git", "push", "--no-verify", "private",
                               "HEAD:refs/heads/main"], cwd=str(repo),
                              capture_output=True, text=True, timeout=300,
                              env=push_env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = subprocess.run(["git", "push", "public", "HEAD:refs/heads/main"],
                             cwd=str(repo), capture_output=True, text=True,
                             timeout=300, env=push_env())
        self.assertNotEqual(out.returncode, 0,
                            "the first push to the public remote landed:\n%s%s"
                            % (out.stdout, out.stderr))
        self.assertIn("scan_refused", out.stdout + out.stderr)

    def test_a_branch_the_remote_already_has_is_not_read_again(self):
        """Red: a known remote_sha scanned remote..local, so a merge re-read it."""
        repo = self.project("merged-known")
        git(["checkout", "-q", "-b", "side"], repo)
        (repo / "side.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "the side branch, with a secret")
        done = subprocess.run(["git", "push", "--no-verify", "origin",
                               "side:refs/heads/side"], cwd=str(repo),
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        git(["fetch", "-q", "origin"], repo)
        git(["checkout", "-q", "-"], repo)
        (repo / "main.txt").write_text("main\n", encoding="utf-8")
        self.commit(repo, "main's own work")
        git(["merge", "-q", "--no-ff", "-m", "the merge", "side"], repo)
        push = self.push(repo)
        self.assertEqual(push.returncode, 0,
                         "a branch the remote already has was read again:\n%s%s"
                         % (push.stdout, push.stderr))

    def test_a_branch_only_local_is_read_whole(self):
        repo = self.project("merged-local")
        git(["checkout", "-q", "-b", "side"], repo)
        (repo / "side.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "the side branch, only here")
        git(["checkout", "-q", "-"], repo)
        (repo / "main.txt").write_text("main\n", encoding="utf-8")
        self.commit(repo, "main's own work")
        git(["merge", "-q", "--no-ff", "-m", "the merge", "side"], repo)
        push = self.push(repo)
        self.assertNotEqual(push.returncode, 0,
                            "a local branch's secret was not read:\n%s%s"
                            % (push.stdout, push.stderr))

    def test_a_project_without_core_uses_the_named_harness(self):
        """A target project has no core/: the hook names the installed harness."""
        repo = self.project("target")
        shutil.rmtree(repo / "core")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "a target project: no core/ of its own"], repo)
        git(["config", "bvh.harness", str(ROOT)], repo)
        (repo / "fine.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.commit(repo, "nothing to see")
        push = self.push(repo)
        self.assertEqual(push.returncode, 0, push.stdout + push.stderr)
        (repo / "bad.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "a secret")
        push = self.push(repo)
        self.assertNotEqual(push.returncode, 0,
                            "the bad push landed in a project without core/:\n%s%s"
                            % (push.stdout, push.stderr))
        self.assertIn("scan_refused", push.stdout + push.stderr)

    def test_a_project_with_no_engine_refuses_by_name(self):
        repo = self.project("no-engine")
        shutil.rmtree(repo / "core")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "no core/, no harness"], repo)
        (repo / "fine.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.commit(repo, "nothing to see")
        push = self.push(repo)
        self.assertNotEqual(push.returncode, 0, push.stdout + push.stderr)
        self.assertIn("harness_unset", push.stdout + push.stderr)
        self.assertIn("git config bvh.harness", push.stdout + push.stderr)

    def test_a_gitlink_is_counted_and_not_read(self):
        repo = self.project("gitlink")
        head = git(["rev-parse", "HEAD"], repo).stdout.strip()
        done = git(["update-index", "--add", "--cacheinfo",
                    "160000,%s,sub" % head], repo)
        self.assertEqual(done.returncode, 0, done.stderr)
        # no `git add -A` here: it would drop the entry (nothing is on disk)
        done = git(["commit", "-qm", "a submodule entry"], repo)
        self.assertEqual(done.returncode, 0, done.stderr)
        (repo / "fine.txt").write_text("an ordinary line\n", encoding="utf-8")
        self.commit(repo, "nothing to see")
        # one object walk over what the remote lacks: asked before the push
        # lands, so the remote still stands at the base and the walk is these
        # two commits. Read from the base's reviewed list; an empty bare would
        # make this fixture's own files a first push's problem instead.
        report = self.mod.prepush_command(
            str(repo), ["refs/heads/main %s refs/heads/main %s"
                        % (git(["rev-parse", "HEAD"], repo).stdout.strip(),
                           "0" * 40)],
            remote="origin", url=str(self.tmp / "gitlink.git"))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["gitlinks"], 0, "a submodule is never listed")
        self.assertGreater(report["blobs"], 0, report)
        push = self.push(repo)
        self.assertEqual(push.returncode, 0, push.stdout + push.stderr)


class Record(Base):
    """One record per project, bound to the engine, and only the probe's trees."""

    def build(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        shutil.copy2(ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        git(["init", "-q", str(repo)], self.tmp)
        git(["config", "core.hooksPath", ".githooks"], repo)
        git(["config", "user.name", "t"], repo)
        git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "the base"], repo)
        return repo

    def state(self):
        folder = self.tmp / "state"
        folder.mkdir(exist_ok=True)
        os.environ["BVH_PATH_STATE"] = str(folder)
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
        return folder

    def test_two_projects_in_one_state_folder_keep_their_own_records(self):
        state = self.state()
        first = self.build("first")
        second = self.build("second")
        body = self.mod.record(str(first))
        self.assertIsNone(body["code"], body)
        self.assertIsNotNone(self.mod.record_problem(str(first))[0])
        # the other project has no record of its own, whatever the folder holds
        missing, code, _why = self.mod.record_problem(str(second))
        self.assertIsNone(missing)
        self.assertEqual(code, "probe_record_missing")
        files = sorted(one.name for one in state.glob("hooks-probe-*.json"))
        self.assertEqual(len(files), 1, files)

    def test_a_worktree_belongs_to_its_project(self):
        self.state()
        repo = self.build("project")
        tree = self.tmp / "lane"
        git(["worktree", "add", "--detach", str(tree), "HEAD"], repo)
        body = self.mod.record(str(repo))
        self.assertIsNone(body["code"], body)
        found, code, why = self.mod.record_problem(str(tree))
        self.assertIsNotNone(found, "%s: %s" % (code, why))

    def test_a_record_that_cannot_be_written_is_named(self):
        # A record whose path is a folder refuses by name, after a passing probe.
        self.state()
        repo = self.build("want-record")
        blocked = self.tmp / "blocked"
        blocked.mkdir()
        with self.assertRaises(self.mod.HookRefused) as caught:
            self.mod.record(str(repo), path=str(blocked))
        self.assertEqual(caught.exception.code, "record_unwritable")
        self.assertFalse(blocked.is_file(), "the folder was replaced by a record")

    def test_a_changed_engine_makes_the_record_stale(self):
        self.state()
        repo = self.build("engine")
        body = self.mod.record(str(repo))
        self.assertIsNone(body["code"], body)
        with open(repo / "core" / "scan_engine.py", "a", encoding="utf-8") as fh:
            fh.write("\n# a changed rule set\n")
        found, code, why = self.mod.record_problem(str(repo))
        self.assertIsNone(found)
        self.assertEqual(code, "probe_record_stale", why)
        self.assertIn("changed", why)

    def test_a_stranger_worktree_entry_survives_the_probe(self):
        repo = self.build("prune")
        away = self.tmp / "away"
        git(["worktree", "add", "--detach", str(away), "HEAD"], repo)
        shutil.rmtree(away, ignore_errors=True)     # its folder is away for now

        def listed():
            out = git(["worktree", "list", "--porcelain"], repo).stdout
            return [os.path.normcase(os.path.realpath(line.split(" ", 1)[1]))
                    for line in out.splitlines() if line.startswith("worktree ")]

        before = listed()
        report = self.mod.probe(str(repo), "pre-push")
        self.assertTrue(report.ok, report.as_dict())
        self.assertIn(os.path.normcase(os.path.realpath(str(away))), listed(),
                      "the probe pruned another worktree's entry")
        self.assertEqual(before, listed())


class Shapes(unittest.TestCase):
    """Part C's shapes, one table, one bare remote per case, real pushes.

    The twelve shapes the second reader saw refused stay refused here; the two
    that got past the hook (a stale remote-tracking ref, UTF-16 without a byte
    order mark) are the r30 reds and are refused too.
    """

    # a digit in the value: an all-letters value is a name, not a secret
    SECRET = "api_key = " + "a" * 21 + "1"
    OTHER = "Bearer " + "b" * 25 + "2"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shapes-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def project(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / module, repo / "core" / module)
        (repo / ".githooks").mkdir()
        shutil.copy2(ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        git(["init", "-q", str(repo)], self.tmp)
        git(["config", "core.hooksPath", ".githooks"], repo)
        git(["config", "user.name", "t"], repo)
        git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        self.commit(repo, "the base")
        bare = self.tmp / ("%s.git" % name)
        bare_remote(bare, self.tmp)
        git(["remote", "add", "origin", str(bare)], repo)
        # 21a: the base on the remote first (hooks off), so the tests that push
        # thereafter are judged with the base's reviewed list, as a real project's
        # second push is; the module a project carries is a known fixture.
        subprocess.run(["git", "push", "--no-verify", "origin",
                        "HEAD:refs/heads/main"], cwd=str(repo),
                       capture_output=True, text=True, timeout=300)
        return repo

    def commit(self, repo, message):
        git(["add", "-A"], repo)
        done = git(["commit", "-qm", message], repo)
        self.assertEqual(done.returncode, 0, done.stderr)

    def push(self, repo, *argv):
        argv = argv or ("origin", "HEAD:refs/heads/main")
        return subprocess.run(["git", "push", *argv], cwd=str(repo),
                              capture_output=True, text=True, timeout=300,
                              env=push_env())

    def refused(self, name, build, *argv):
        repo = self.project(name)
        build(repo)
        done = self.push(repo, *(argv or ("origin", "HEAD:refs/heads/main")))
        self.assertNotEqual(done.returncode, 0,
                            "%s landed:\n%s%s" % (name, done.stdout,
                                                  done.stderr))
        return repo

    def test_1_the_tip(self):
        def build(repo):
            (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "the secret")
        self.refused("tip", build)

    def test_2_two_refs_one_push(self):
        def build(repo):
            (repo / "one.txt").write_text("clean\n", encoding="utf-8")
            self.commit(repo, "clean")
            git(["checkout", "-q", "-b", "other"], repo)
            (repo / "two.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "the secret on the second branch")
            git(["checkout", "-q", "-"], repo)
        self.refused("two-refs", build, "origin", "HEAD:refs/heads/main",
                     "other:refs/heads/other")

    def test_3_force_over_a_ref_the_remote_has(self):
        repo = self.project("force")
        (repo / "one.txt").write_text("clean\n", encoding="utf-8")
        self.commit(repo, "clean")
        first = self.push(repo)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "now with the secret")
        done = self.push(repo, "--force", "origin", "HEAD:refs/heads/main")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_4_tags(self):
        def build(repo):
            (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "the secret")
            git(["tag", "-a", "v1", "-m", "a tag"], repo)
        self.refused("tags", build, "origin", "--tags")

    def test_5_a_tag_on_a_blob(self):
        def build(repo):
            (repo / "blob.txt").write_text(self.SECRET, encoding="utf-8")
            blob = git(["hash-object", "-w", "blob.txt"], repo).stdout.strip()
            git(["tag", "-a", "blob-tag", "-m", "a tag on a blob", blob], repo)
        self.refused("blob-tag", build, "origin", "refs/tags/blob-tag")

    def test_6_an_octopus_merge(self):
        def build(repo):
            (repo / "notes.txt").write_text("base\n", encoding="utf-8")
            self.commit(repo, "notes")
            for branch in ("one", "two"):
                git(["checkout", "-q", "-b", branch], repo)
                (repo / ("%s.txt" % branch)).write_text(branch + "\n",
                                                        encoding="utf-8")
                self.commit(repo, branch)
                git(["checkout", "-q", "-"], repo)
            git(["merge", "-q", "--no-ff", "one", "two"], repo)
            (repo / "notes.txt").write_text("resolved\n" + self.SECRET,
                                            encoding="utf-8")
            self.commit(repo, "the octopus resolution")
        self.refused("octopus", build)

    def test_7_a_rename(self):
        def build(repo):
            (repo / "before.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "the secret")
            git(["mv", "before.txt", "after.txt"], repo)
            self.commit(repo, "renamed")
        self.refused("rename", build)

    def test_8_a_name_that_begins_with_a_dash(self):
        def build(repo):
            (repo / "-dash.txt").write_text(self.SECRET, encoding="utf-8")
            self.commit(repo, "a dash name")
        self.refused("dash-name", build)

    def test_9_a_remote_named_with_a_slash(self):
        repo = self.project("slash-remote")
        bare = self.tmp / "slash.git"
        bare_remote(bare, self.tmp)
        git(["remote", "add", "a/b", str(bare)], repo)
        (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "the secret")
        done = self.push(repo, "a/b", "HEAD:refs/heads/main")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_10_a_stale_remote_tracking_ref(self):
        """Red: the remote was reset, our memory said it had the commit."""
        repo = self.project("stale")
        (repo / "one.txt").write_text(self.SECRET, encoding="utf-8")
        self.commit(repo, "the secret")
        quiet = self.push(repo, "--no-verify", "origin",
                          "HEAD:refs/heads/main")
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        git(["fetch", "-q", "origin"], repo)
        # the remote is reset away: the commit is gone there, our memory is not
        git(["update-ref", "-d", "refs/heads/main"], self.tmp / "stale.git")
        (repo / "two.txt").write_text("more\n", encoding="utf-8")
        self.commit(repo, "and a clean commit on top")
        done = self.push(repo, "origin", "HEAD:refs/heads/main")
        self.assertNotEqual(done.returncode, 0,
                            "a stale tracking ref let the push through:\n%s%s"
                            % (done.stdout, done.stderr))

    def test_11_a_shallow_clone(self):
        origin = self.project("shallow-source")
        (origin / "one.txt").write_text("clean\n", encoding="utf-8")
        self.commit(origin, "clean")
        first = self.push(origin)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        clone = self.tmp / "shallow"
        git(["clone", "-q", "--depth", "1", "file://%s" % (
            self.tmp / "shallow-source.git"), str(clone)], self.tmp)
        for name, value in (("user.name", "t"), ("user.email", "t@e"),
                            # a clone does not inherit core.hooksPath: a project
                            # whose checkout has its hooks in force sets it here,
                            # as this repository's own checkout does
                            ("core.hooksPath", ".githooks")):
            git(["config", name, value], clone)
        (clone / "secret.txt").write_text(self.SECRET, encoding="utf-8")
        git(["add", "-A"], clone)
        git(["commit", "-qm", "the secret"], clone)
        done = subprocess.run(["git", "push", "origin", "HEAD:refs/heads/main"],
                              cwd=str(clone), capture_output=True, text=True,
                              timeout=300, env=push_env())
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("scan_refused", done.stdout + done.stderr)

    def test_12_an_lfs_pointer_shaped_file(self):
        def build(repo):
            (repo / "pointed.bin").write_text(
                "version https://git-lfs.github.com/spec/v1\n"
                "oid sha256:%s\nsize 12\n" % ("c" * 64), encoding="utf-8")
            (repo / "carried.txt").write_text(self.OTHER + "\n",
                                              encoding="utf-8")
            self.commit(repo, "a pointer and a bearer")
        self.refused("lfs-pointer", build)

    def test_13_a_large_file(self):
        def build(repo):
            (repo / "big.txt").write_text(
                "an ordinary line\n" * 600000 + self.SECRET, encoding="utf-8")
            self.commit(repo, "a big file, the secret at its end")
        self.refused("big", build)

    def test_14_utf16_without_a_byte_order_mark(self):
        """Red: UTF-16LE without a BOM is UTF-8 with NULs; nothing matched."""
        def build(repo):
            (repo / "wide.txt").write_bytes(
                self.SECRET.encode("utf-16-le"))
            self.commit(repo, "a BOM-less UTF-16 secret")
        self.refused("utf16", build)


class Use(unittest.TestCase):
    """Three faults of real use: a token in a URL, many refs, a login the hook
    must not strip."""

    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="use-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def project(self, name):
        repo = self.tmp / name
        (repo / "core").mkdir(parents=True)
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / module, repo / "core" / module)
        git(["init", "-q", str(repo)], self.tmp)
        git(["config", "user.name", "t"], repo)
        git(["config", "user.email", "t@e"], repo)
        (repo / "README").write_text("a fixture\n", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "the base"], repo)
        return repo

    def bare(self, name):
        bare = self.tmp / ("%s.git" % name)
        bare_remote(bare, self.tmp)
        return bare

    def line(self, repo, remote_sha="0" * 40):
        head = git(["rev-parse", "HEAD"], repo).stdout.strip()
        return ["refs/heads/main %s refs/heads/main %s" % (head, remote_sha)]

    def test_a_bare_url_push_names_the_remote_without_its_token(self):
        """git gives the URL as the remote's *name* when the push has no name."""
        repo = self.project("token-name")
        token = "t0ken-" + "s3cr3t" * 3
        url = "https://user:%s@127.0.0.1:1/x.git" % token
        import io
        report = self.mod.prepush_command(str(repo), io.StringIO(""),
                                             remote=url, url=url)
        self.assertNotIn(token, json.dumps(report))
        self.assertIn("127.0.0.1", report["remote"])

    def test_a_url_with_a_token_is_not_in_the_answer(self):
        """Red: the answer carried `url`, and a URL can hold a token."""
        repo = self.project("token")
        token = "t0ken-" + "s3cr3t" * 3
        report = self.mod.prepush_command(
            str(repo), self.line(repo), remote="origin",
            url="https://user:%s@127.0.0.1:1/x.git" % token)
        self.assertEqual(report["code"], "remote_unreadable", report)
        self.assertNotIn("url", report)
        self.assertNotIn(token, json.dumps(report),
                         "the made-up token is in the answer")

    def test_a_push_without_python_on_the_path_is_refused(self):
        """The shipped hook starts `python` by name: no python, no pass.

        The probe puts the running interpreter first; a user's push does not.
        A PATH without python (git's own folder only) makes the hook refuse —
        never silently pass. Red: the push would land if the hook ignored the
        failure to start its verb.
        """
        repo = self.project("no-python")
        (repo / ".githooks").mkdir()
        shutil.copy2(ROOT / ".githooks" / "pre-push",
                     repo / ".githooks" / "pre-push")
        git(["config", "core.hooksPath", ".githooks"], repo)
        git(["config", "bvh.harness", str(ROOT)], repo)
        (repo / "one.txt").write_text("an ordinary line\n", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "clean"], repo)
        bare = self.bare("no-python")
        git(["remote", "add", "origin", str(bare)], repo)
        # 21a: the base goes on the remote first (hooks off), so the pushed
        # delta is the clean commit alone; a first push of a tree whose files
        # a rule matches is another case, and needs a person's reviewed list.
        seeded = subprocess.run(["git", "push", "--no-verify", "origin",
                                 "HEAD~1:refs/heads/main"], cwd=str(repo),
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(seeded.returncode, 0,
                         seeded.stdout + seeded.stderr)
        # the caller's PATH without any folder that holds a `python`; git, sh and
        # the rest stay, so the hook starts and only its interpreter is missing
        folders = [one for one in os.environ["PATH"].split(os.pathsep)
                   if one and not shutil.which("python", path=one)
                   and not os.path.exists(os.path.join(one, "python"))]
        env = {key: value for key, value in os.environ.items()
               if key.upper() != "PATH"}

        def push(path):
            done = subprocess.run(
                ["git", "push", "origin", "HEAD:refs/heads/main"], cwd=str(repo),
                capture_output=True, text=True, timeout=300,
                env=dict(env, PATH=path))
            return done.returncode, done.stdout + done.stderr

        code, out = push(os.pathsep.join(folders))
        self.assertNotEqual(code, 0, "a push with no python landed:\n" + out)
        self.assertIn("pre-push: the project's scan refused", out)
        # the twin: the same push, with an interpreter
        code, out = push(push_env()["PATH"])
        self.assertEqual(code, 0, out)

    def test_1500_refs_do_not_overflow_the_command_line(self):
        """Red: the remote's shas went on argv; ~750 refs pass 32767 characters."""
        import time
        repo = self.project("many-refs")
        bare = self.bare("many-refs")
        git(["remote", "add", "origin", str(bare)], repo)
        # 21a: the base goes on the remote first (hooks off), so the judged push
        # brings the clean commit alone and has a commit on the remote to read a
        # reviewed list from; the many refs are what this case measures.
        seeded = subprocess.run(["git", "push", "--no-verify", "origin",
                                 "HEAD:refs/heads/main"], cwd=str(repo),
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(seeded.returncode, 0,
                         seeded.stdout + seeded.stderr)
        # 1500 distinct blobs in ONE fast-import each side (no files to write),
        # and one tag ref to each in the bare
        stream = []
        for index in range(1500):
            body = "ref %d" % index
            stream += ["blob", "mark :%d" % (index + 1),
                       "data %d" % len(body), body]
        feed = chr(10).join(stream) + chr(10)
        marks = self.tmp / "marks.txt"
        # bytes, never text: a text-mode stdin writes CRLF and fast-import
        # reads it as part of the command
        imported = subprocess.run(
            ["git", "fast-import", "--quiet", "--export-marks=%s" % marks],
            cwd=str(repo), input=feed.encode("utf-8"), capture_output=True,
            timeout=600)
        self.assertEqual(imported.returncode, 0, imported.stderr[-400:])
        shas = [line.split()[1] for line in marks.read_text().splitlines()
                if len(line.split()) == 2]
        self.assertEqual(len(shas), 1500)
        theirs = subprocess.run(["git", "--git-dir", str(bare), "fast-import",
                                 "--quiet"], input=feed.encode("utf-8"),
                                capture_output=True, timeout=600)
        self.assertEqual(theirs.returncode, 0, theirs.stderr[-400:])
        feed = chr(10).join("create refs/tags/t%04d %s" % (index, sha)
                           for index, sha in enumerate(shas)) + chr(10)
        made = subprocess.run(["git", "--git-dir", str(bare), "update-ref",
                               "--stdin"], input=feed.encode("utf-8"),
                              capture_output=True, timeout=600)
        self.assertEqual(made.returncode, 0, made.stderr)
        (repo / "clean.txt").write_text("an ordinary line", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "a clean commit"], repo)
        started = time.time()
        report = self.mod.prepush_command(str(repo), self.line(repo),
                                          remote="origin", url=str(bare))
        seconds = time.time() - started
        self.assertTrue(report["ok"], report)
        self.assertGreaterEqual(report["asked"], 1500, report)
        self.assertGreaterEqual(report["excluded"], 1500, report)
        print("1500 refs: %.1f s, %d asked, %d excluded"
              % (seconds, report["asked"], report["excluded"]))

    def test_a_login_given_by_c_on_the_push_is_kept_for_the_question(self):
        """Red: dropping every GIT_* refused a push that logs in through -c.

        The push reaches its remote only through `url.<bare>.insteadOf` given by
        the environment (`GIT_CONFIG_COUNT`, as `git -c` sets it). The hook's
        question must inherit it, or a push that works is refused as
        `remote_unreadable`.
        """
        repo = self.project("insteadof")
        bare = self.bare("insteadof")
        (repo / "one.txt").write_text("an ordinary line\n", encoding="utf-8")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "clean"], repo)
        reached = "https://example.invalid/mirror.git"
        env = dict(os.environ,
                   GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="url.%s.insteadOf" % bare,
                   GIT_CONFIG_VALUE_0=reached)
        done = subprocess.run(["git", "push", reached,
                               "HEAD:refs/heads/main"], cwd=str(repo),
                              capture_output=True, text=True,
                              env=push_env(**env), timeout=300)
        self.assertEqual(done.returncode, 0,
                         "a push that logs in through -c was refused:\n%s%s"
                         % (done.stdout, done.stderr))

    def test_the_question_loses_a_token_from_the_url_it_cannot_reach(self):
        token = "t0ken-" + "s3cr3t" * 3
        repo = self.project("unreachable")
        report = self.mod.prepush_command(
            str(repo), self.line(repo), remote="origin",
            url="ssh://git:%s@127.0.0.1:1/nowhere.git" % token)
        self.assertEqual(report["code"], "remote_unreadable", report)
        self.assertNotIn(token, json.dumps(report))


class Cli(Base):
    def test_no_command_leaves_bytecode_in_the_project(self):
        """53: the four commands a person runs in a project write no __pycache__,
        even with the environment's two names absent."""
        import tempfile
        for name in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
            if name in os.environ:
                self.addCleanup(os.environ.__setitem__, name, os.environ[name])
            os.environ.pop(name, None)
        state = Path(tempfile.mkdtemp(prefix="cli-state-"))
        self.addCleanup(shutil.rmtree, state, True)
        os.environ["BVH_PATH_STATE"] = str(state)
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
        (self.repo / "core").mkdir()
        for module in ("hooks_check.py", "scan_engine.py"):
            shutil.copy2(ROOT / "core" / module, self.repo / "core" / module)
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push",
                        (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8"))
        git(["add", "-A"], self.repo)
        git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
             "its own engine"], self.repo)

        def run(*argv):
            # the project's own module, the user's own interpreter
            return subprocess.run(
                [sys.executable, str(self.repo / "core" / "hooks_check.py"), *argv],
                cwd=str(self.repo), capture_output=True, text=True, timeout=600)

        for argv in (("--repo", str(self.repo), "--probe"),
                     ("--repo", str(self.repo), "--record"),
                     ("--repo", str(self.repo), "--certify"),
                     ("--repo", str(self.repo))):
            done = run(*argv)
            status = git(["status", "--porcelain", "--ignored"], self.repo)
            self.assertEqual(status.stdout.strip(), "",
                             "%s left files:\n%s\n%s"
                             % (" ".join(argv), status.stdout, done.stderr[-400:]))
        # and the record it made is a passing one (53: the cache was the fault)
        self.assertIsNone(json.loads(run("--repo", str(self.repo),
                                         "--certify").stdout)["code"])

    def test_the_cli_exits_one_with_the_code(self):
        run = self.cli("--repo", str(self.repo))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "hooks_path_unset")

    def test_the_cli_probes_a_hook(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, good = self.probe_files()
        run = self.cli("--repo", str(self.repo), "--hook", "pre-push",
                       "--probe-seeded", str(bad), "--probe-clean", str(good))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_the_cli_refuses_one_probe_flag(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        bad, _good = self.probe_files()
        run = self.cli("--repo", str(self.repo), "--hook", "pre-push",
                       "--probe-seeded", str(bad))
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "probe_flag_missing")

    def test_the_cli_refuses_a_tree_with_no_record(self):
        # A hook installed and never shown refusing is refused by name.
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        target = Path(self.repo) / "hooks-probe.json"
        run = self.cli("--repo", str(self.repo), "--certify",
                       "--record-path", str(target))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "probe_record_missing")
        self.assertFalse(target.exists(), "certifying writes nothing")
        # the shipped command that makes one answers 0, and the record then
        # stands for the same hooks and gate
        made = self.cli("--repo", str(self.repo), "--record",
                        "--record-path", str(target))
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertEqual(json.loads(made.stdout)["code"], None)
        again = self.cli("--repo", str(self.repo), "--certify",
                         "--record-path", str(target))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIsNone(json.loads(again.stdout)["code"])
        # a hook that changes after the record does not certify: r43's rule
        # names the reason — the hook in force is no longer the shipped one
        self.write_hook("pre-push", HOOK_REFUSES + "# another line\n")
        stale = self.cli("--repo", str(self.repo), "--certify",
                         "--record-path", str(target))
        self.assertEqual(stale.returncode, 1, stale.stdout + stale.stderr)
        self.assertEqual(json.loads(stale.stdout)["code"], "hook_not_shipped")


if __name__ == "__main__":
    unittest.main()
