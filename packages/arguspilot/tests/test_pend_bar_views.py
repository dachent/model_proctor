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
