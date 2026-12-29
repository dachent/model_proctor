#!/usr/bin/env python3
"""The S9 and plan 1.3 pending rows, driven through their shipped CLIs.

Each test starts the module as a process over a temporary tree: the pre-push
manifest for plan 1.3's denylist, the drift read for plan 1.3's tags, and the
tracker view's `propose` for plan 1.3's ticket de-dup. The refusal and its clean
twin differ in the input only.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(PKG))
PYTHON = sys.executable
MANIFEST = os.path.join(PKG, "bar", "manifest.py")
DRIFT = os.path.join(PKG, "bar", "drift.py")
VIEWS = os.path.join(PKG, "views.py")


def run_module(module, argv, files):
    """Write the files into a temporary tree and run the module there."""
    tree = tempfile.mkdtemp(prefix="bvh-pend-")
    for name, text in files.items():
        path = os.path.join(tree, name)
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text if isinstance(text, str) else json.dumps(text))
    done = subprocess.run([PYTHON, module] + argv, cwd=tree,
                          capture_output=True, text=True, timeout=300)
    code = None
    text = (done.stdout or "").strip()
    try:
        code = json.loads(text).get("code") or None
    except ValueError:
        pass
    for line in reversed((done.stdout or "").splitlines()):
        if code:
            break
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            code = json.loads(line).get("code") or None
        except ValueError:
            continue
    return done.returncode, code, done.stdout or "", done.stderr or ""


MANIFEST_FILE = {"schema": "bvh.ab.manifest/1", "workflows": ["CI"]}
WORKFLOW = "name: CI\njobs:\n  suites:\n    runs-on: x\n"
PREPUSH = {"schema": "bvh.prepush/1", "python": "3.10",
           "workflows": {"CI": [".github/workflows/ci.yml"]}, "jobs": []}
PREPUSH_TWIN = dict(PREPUSH, jobs=[{"job": "CI", "name": "scope", "cost_s": 1,
                                   "command": ["python", "-c", "pass"]}])
PREPUSH_ARGS = ["prepush", "--root", "tree", "--paths", "paths.json",
                "--denylist", "list.json"]


def _git(folder, *argv):
    done = subprocess.run(["git", "-C", folder] + list(argv),
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv), done.stderr))
    return done.stdout


class GitRepo:
    """A real repository in a temporary folder, with one base commit."""

    def __init__(self):
        self.folder = tempfile.mkdtemp(prefix="bvh-pend-git-")
        _git(self.folder, "init", "-q", "-b", "main")
        _git(self.folder, "config", "user.email", "seed@example.invalid")
        _git(self.folder, "config", "user.name", "seed")
        self.write("README.md", "base\n")
        self.write("secrets/keep.txt", "kept\n")
        _git(self.folder, "add", "-A")
        _git(self.folder, "commit", "-q", "-m", "base")
        # the work is a branch: on `main` itself no commit differs from the base
        _git(self.folder, "checkout", "-q", "-b", "work")

    def write(self, name, text):
        path = os.path.join(self.folder, name)
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def prepush_files(self, environ=None):
        """The manifest, the workflow and a cheap step, as a project ships them."""
        self.write("docs/ab/manifest.json", json.dumps(MANIFEST_FILE))
        self.write(".github/workflows/ci.yml", WORKFLOW)
        self.write(".bvh/prepush.json", json.dumps(PREPUSH_TWIN))
        self.write("commit-denylist.json", json.dumps({"paths": ["secrets/"]}))

    def run_prepush(self, argv=None):
        argv = argv or ["prepush", "--root", ".", "--base", "main",
                        "--denylist", "commit-denylist.json"]
        done = subprocess.run([PYTHON, MANIFEST] + argv, cwd=self.folder,
                              capture_output=True, text=True, timeout=300)
        code = None
        try:
            code = json.loads((done.stdout or "").strip()).get("code") or None
        except ValueError:
            pass
        return done.returncode, code, done.stdout or "", done.stderr or ""


def prepush_files(paths, steps):
    return {"tree/docs/ab/manifest.json": json.dumps(MANIFEST_FILE),
            "tree/.github/workflows/ci.yml": WORKFLOW,
            "tree/.bvh/prepush.json": json.dumps(steps),
            "paths.json": json.dumps(paths),
            "list.json": json.dumps({"paths": ["secrets/"]})}


class Prepush(unittest.TestCase):

    def test_a_path_on_the_local_denylist_is_commit_denied(self):
        status, code, out, err = run_module(
            MANIFEST, PREPUSH_ARGS,
            prepush_files(["secrets/id_rsa", "README.md"], PREPUSH))
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "commit_denied", out + err)
        status, code, out, err = run_module(
            MANIFEST, PREPUSH_ARGS,
            prepush_files(["README.md"], PREPUSH_TWIN))
        self.assertEqual(status, 0, out + err)

    def test_a_missing_list_refuses_nothing_and_says_so(self):
        files = prepush_files(["README.md"], PREPUSH_TWIN)
        del files["list.json"]
        status, code, out, err = run_module(
            MANIFEST, ["prepush", "--root", "tree", "--paths", "paths.json",
                       "--denylist", "absent.json"], files)
        self.assertEqual(status, 0, out + err)
        self.assertIn('"denylist"', out)
        self.assertIn("absent", out)

    def test_a_list_that_cannot_be_read_is_refused(self):
        files = prepush_files(["README.md"], PREPUSH_TWIN)
        files["list.json"] = "{not json"
        status, code, out, err = run_module(MANIFEST, PREPUSH_ARGS, files)
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "denylist_unread", out + err)

    def test_a_list_with_a_non_string_entry_is_refused(self):
        files = prepush_files(["README.md"], PREPUSH_TWIN)
        files["list.json"] = json.dumps({"paths": ["secrets/", 7]})
        status, code, out, err = run_module(MANIFEST, PREPUSH_ARGS, files)
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "denylist_unread", out + err)

    def test_an_unreadable_paths_file_is_refused(self):
        files = prepush_files(["README.md"], PREPUSH_TWIN)
        files["paths.json"] = "{not json"
        status, code, out, err = run_module(MANIFEST, PREPUSH_ARGS, files)
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "paths_unread", out + err)


class PrepushGit(unittest.TestCase):
    """The added paths the push reads from git itself, against the base."""

    def test_an_added_denied_file_is_commit_denied(self):
        repo = GitRepo()
        repo.prepush_files()
        repo.write("secrets/id_rsa", "a key\n")
        _git(repo.folder, "add", "secrets/id_rsa")
        status, code, out, err = repo.run_prepush()
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "commit_denied", out + err)

    def test_a_rename_into_a_denied_folder_is_commit_denied(self):
        repo = GitRepo()
        repo.prepush_files()
        repo.write("notes.txt", "notes\n")
        _git(repo.folder, "add", "notes.txt")
        _git(repo.folder, "commit", "-q", "-m", "notes")
        _git(repo.folder, "mv", "notes.txt", "secrets/notes.txt")
        status, code, out, err = repo.run_prepush()
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "commit_denied", out + err)

    def test_a_denied_file_deleted_again_before_the_push_is_still_denied(self):
        repo = GitRepo()
        repo.prepush_files()
        repo.write("secrets/id_rsa", "a key\n")
        _git(repo.folder, "add", "secrets/id_rsa")
        _git(repo.folder, "commit", "-q", "-m", "oops")
        _git(repo.folder, "rm", "-q", "secrets/id_rsa")
        _git(repo.folder, "commit", "-q", "-m", "gone")
        status, code, out, err = repo.run_prepush()
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "commit_denied", out + err)

    def test_the_name_s_case_and_alphabet_hide_nothing(self):
        for name in ("Secrets/key.txt", "secrets/\u010d\u0141\u0410.txt"):
            with self.subTest(name=ascii(name)):
                repo = GitRepo()
                repo.prepush_files()
                repo.write(name, "a key\n")
                _git(repo.folder, "add", "-A")
                status, code, out, err = repo.run_prepush()
                self.assertNotEqual(status, 0, out + err)
                self.assertEqual(code, "commit_denied", out + err)

    def test_a_clean_commit_runs_the_plan(self):
        repo = GitRepo()
        repo.prepush_files()
        repo.write("src/app.py", "print('ok')\n")
        _git(repo.folder, "add", "src/app.py")
        status, code, out, err = repo.run_prepush()
        self.assertEqual(status, 0, out + err)


SETTINGS = {"refs": {"main": [["required_approvals", "present",
                               "required: 1"]]},
            "expected": {"main": {"required_approvals": "present"}},
            "tags": ["v9"], "recorded_tags": ["v8"], "now": 1000.0}


class Drift(unittest.TestCase):

    def test_a_tag_no_harness_record_made_is_tag_unrecorded(self):
        status, code, out, err = run_module(
            DRIFT, ["drift", "--settings", "settings.json"],
            {"settings.json": json.dumps(SETTINGS)})
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "tag_unrecorded", out + err)
        status, code, out, err = run_module(
            DRIFT, ["drift", "--settings", "settings.json"],
            {"settings.json": json.dumps(dict(SETTINGS, tags=["v8"]))})
        self.assertEqual(status, 0, out + err)


TRACKER = [{"ticket": "PROJ-7", "title": "Fix the widget", "state": "TODO"}]


class Propose(unittest.TestCase):

    def test_a_title_that_normalises_to_an_open_one_is_refused(self):
        status, code, out, err = run_module(
            VIEWS, ["propose", "--tracker", "tracker.json", "--title",
                    "fix the   widget"],
            {"tracker.json": json.dumps(TRACKER)})
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(code, "duplicate_title", out + err)
        self.assertIn("PROJ-7", out)
        status, code, out, err = run_module(
            VIEWS, ["propose", "--tracker", "tracker.json", "--title",
                    "a different thing"],
            {"tracker.json": json.dumps(TRACKER)})
        self.assertEqual(status, 0, out + err)

    def test_a_closed_ticket_with_the_title_does_not_block(self):
        rows = [dict(TRACKER[0], state="DONE")]
        status, code, out, err = run_module(
            VIEWS, ["propose", "--tracker", "tracker.json", "--title",
                    "fix the   widget"],
            {"tracker.json": json.dumps(rows)})
        self.assertEqual(status, 0, out + err)


if __name__ == "__main__":
    unittest.main()
