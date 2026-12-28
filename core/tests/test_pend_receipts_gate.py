#!/usr/bin/env python3
"""The S5 pending rows, driven through the module CLIs that ship them.

Every test starts the module under test as a process, writes a scene into a
temporary tree and reads the refusal code from stdout — the same entry point
`docs/controls/registry/core__receipt_store.json` and
`core__outbound_gate.json` seed. A seed that calls the library would prove the
library, not the path a user runs.

The duplicate ids share their acceptance test with the row they duplicate: one
code, one module, one seed.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
PYTHON = sys.executable
RECEIPT_STORE = os.path.join(REPO, "core", "receipt_store.py")
OUTBOUND_GATE = os.path.join(REPO, "core", "outbound_gate.py")

RECEIPT = {"id": "R-1", "tree_hash": "tree-head", "acceptance_item": "row 16"}
GOOD = {"mode": "issue", "receipts": [RECEIPT]}
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
GATE_BODY = {"policy": POLICY, "interface": "TrackerAdapter",
             "method": "comment", "args": ["PROJ-1", "a plain note", "bvh:1"]}


def run_scene(module, scene, files=None):
    """Run one scene through the module's own CLI; (exit, code, stdout, stderr)."""
    tree = tempfile.mkdtemp(prefix="bvh-pend-")
    body = {"scene.json": json.dumps(scene)}
    body.update(files or {})
    for name, text in body.items():
        path = os.path.join(tree, name)
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    done = subprocess.run(
        [PYTHON, module, "--scene", os.path.join(tree, "scene.json")],
        cwd=tree, capture_output=True, text=True, timeout=300)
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


class SceneCase(unittest.TestCase):
    """One refusal and its clean twin, through one shipped module CLI."""

    module = RECEIPT_STORE

    def assert_refused(self, code, scene, twin, files=None, twin_files=None):
        status, found, out, err = run_scene(self.module, scene, files)
        self.assertNotEqual(status, 0, out + err)
        self.assertEqual(found, code, out + err)
        status, found, out, err = run_scene(self.module, twin, twin_files)
        self.assertEqual(status, 0, out + err)


class Receipts(SceneCase):

    module = RECEIPT_STORE

    def test_a_receipt_for_another_tree_is_receipt_tree_mismatch(self):
        self.assert_refused(
            "receipt_tree_mismatch",
            {"mode": "issue",
             "receipts": [dict(RECEIPT, observed_tree_hash="tree-other")]},
            GOOD)

    def test_the_same_receipt_id_twice_is_receipt_exists(self):
        self.assert_refused(
            "receipt_exists",
            {"mode": "issue",
             "receipts": [RECEIPT, dict(RECEIPT, acceptance_item="row 17")]},
            GOOD)

    def test_a_field_outside_its_list_is_receipt_incomplete(self):
        self.assert_refused(
            "receipt_incomplete",
            {"mode": "issue", "receipts": [dict(RECEIPT,
                                                provider_kind="local")]},
            GOOD)

    def test_an_empty_field_is_receipt_incomplete(self):
        self.assert_refused(
            "receipt_incomplete",
            {"mode": "issue", "receipts": [dict(RECEIPT, assignment_id="")]},
            GOOD)

    def test_a_spool_supplied_result_is_refused(self):
        self.assert_refused(
            "receipt_spool_supplied",
            {"mode": "issue", "receipts": [dict(RECEIPT, origin="spool")]},
            GOOD)

    def test_an_unknown_origin_is_refused(self):
        self.assert_refused(
            "receipt_origin_unknown",
            {"mode": "issue", "receipts": [dict(RECEIPT,
                                                origin="a provider")]},
            GOOD)

    def test_a_store_without_its_receipts_table_is_schema_refused(self):
        self.assert_refused("schema_refused",
                            {"mode": "read", "no_store": True, "id": "R-1"},
                            GOOD)

    def test_a_read_without_an_id_is_argument_missing(self):
        self.assert_refused("argument_missing", {"mode": "read", "id": ""}, GOOD)

    def test_a_store_held_by_another_writer_is_lock_held(self):
        self.assert_refused("lock_held",
                            {"mode": "issue", "busy": True,
                             "receipts": [RECEIPT]},
                            GOOD)


class Gate(SceneCase):

    module = OUTBOUND_GATE

    def test_an_unreadable_incident_store_is_lane_blocked(self):
        self.assert_refused("lane_blocked", dict(GATE_BODY, no_incidents=True),
                            GATE_BODY)

    def test_a_secret_in_a_tracked_body_is_policy_refused(self):
        secret = dict(GATE_BODY, args=["PROJ-1",
                                       "the key is AKIA" + "A" * 16 + " ok",
                                       "bvh:1"])
        self.assert_refused("policy_refused", secret, GATE_BODY)

    def test_a_token_and_a_ssn_in_a_tracker_body_are_refused(self):
        content = dict(GATE_BODY, args=[
            "PROJ-1", "patient 123-45-6789 token " + "ghp_" + "a" * 36,
            "bvh:1"])
        self.assert_refused("policy_refused", content, GATE_BODY)

    def test_a_store_held_by_another_writer_is_lock_held(self):
        self.assert_refused("lock_held", dict(GATE_BODY, busy=True), GATE_BODY)

    def test_a_token_prefixed_by_an_identifier_is_refused(self):
        """58 (b): `\\b` does not break between `_` and `sk-`."""
        for token in ("prod_sk-" + "a" * 36, "x_ghp_" + "a" * 36):
            scene = dict(GATE_BODY, args=["PROJ-1", "note " + token, "bvh:1"])
            self.assert_refused("policy_refused", scene, GATE_BODY)

    def test_a_marker_inside_a_key_does_not_free_it(self):
        """58 (a): only a WHOLE piece is a marker — `ghp_aaaDUMMYaaa` is a key."""
        for token in ("ghp_" + "a" * 16 + "DUMMY" + "a" * 16,
                      "sk-" + "SAMPLE" + "1234567890abcdefghijkl"):
            scene = dict(GATE_BODY, args=["PROJ-1", "note " + token, "bvh:1"])
            self.assert_refused("policy_refused", scene, GATE_BODY)
        # the whole piece still frees it: the fixture's own shape stays allowed
        whole = dict(GATE_BODY,
                     args=["PROJ-1", "key AKIADUMMY" + "0" * 16, "bvh:1"])
        status, _found, out, err = run_scene(OUTBOUND_GATE, whole)
        self.assertEqual(status, 0, out + err)


class CliScene(unittest.TestCase):
    """The bar's `receipts` verb keeps the hook's reader; the store's modes are
    the store's own runner, and every scene removes the folder it made."""

    CLI = os.path.join(REPO, "packages", "arguspilot", "bar", "cli.py")

    def _scene_dirs(self):
        root = tempfile.gettempdir()
        return {name for name in os.listdir(root)
                if name.startswith("bvh-scene-")}

    def test_the_store_modes_go_through_the_store_runner(self):
        before = self._scene_dirs()
        tree = tempfile.mkdtemp(prefix="bvh-pend-")
        with open(os.path.join(tree, "scene.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(GOOD, handle)
        done = subprocess.run(
            [PYTHON, self.CLI, "receipts", "--scene",
             os.path.join(tree, "scene.json")],
            cwd=tree, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('"issued"', done.stdout)
        self.assertEqual(self._scene_dirs() - before, set(),
                         "a scene left its temporary folder behind")


if __name__ == "__main__":
    unittest.main()
