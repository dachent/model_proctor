#!/usr/bin/env python3
"""WIRE-D: the ported dispatch checks' bad cases, fed to the newer functions.

`docs/steps/S-IMP.md` line 84 says "S5 wires the kept checks into the bar
evaluator". The bar holds no task file, no worktree manifest, no spine file and
no intake folder (`gov/dispatch.py` has none of them: S-IMP dropped those data
sources), so the checks cannot run at the bar's moment. Each row of the table in
`docs/steps/S5.md` names the failure a check stops and the newer function that
stops the same failure in the harness as built; this file proves the ones that
can be shown without a live host:

  * `check_worktree`'s bad case (a write outside the declared roots) is refused
    by `core/paths.py::resolve`;
  * `check_collisions`' bad case (a second holder of one branch/worktree) is
    refused by `lease_store.LeaseStore.acquire`;
  * `check_plan`'s bad case (an unpublished plan) is refused by
    `plan_publish.dispatchable`;
  * `check_receipt`'s bad case (a receipt for another tree) is refused by the
    receipt store.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_d_checks.py" -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import paths  # noqa: E402
import plan_publish  # noqa: E402
import receipt_store  # noqa: E402
import state_schema  # noqa: E402


class Worktree(unittest.TestCase):

    def test_a_write_outside_the_declared_roots_is_refused(self):
        # the old check's bad case: a manifest path outside the allowed roots
        target = os.path.join(tempfile.gettempdir(), "outside-every-root",
                              "file.txt")
        with self.assertRaises(paths.PathRefused) as caught:
            paths.resolve("write", target, role=paths.ROLE_AGENT)
        self.assertEqual(caught.exception.reason, "out_of_root")
        inside = paths.get("scratch", {}) / "bvh-wire-d-twin.txt"
        self.assertTrue(paths.resolve("write", inside, role=paths.ROLE_OWNER))


class Collisions(unittest.TestCase):

    def test_a_second_holder_of_one_worktree_is_refused(self):
        folder = tempfile.mkdtemp(prefix="bvh-lease-")
        self.addCleanup(shutil.rmtree, folder, True)
        store = lease_store.LeaseStore(os.path.join(folder, "leases.db"),
                                       create=True)
        self.addCleanup(store.close)
        worktree = os.path.join(folder, "wt")
        os.makedirs(worktree)
        first = store.acquire("worktree", worktree, "owner-a")
        self.assertTrue(first)
        with self.assertRaises(Exception) as caught:
            store.acquire("worktree", worktree, "owner-b")
        self.assertIn("lease", str(getattr(caught.exception, "code", "")).lower())


class Plan(unittest.TestCase):

    def test_an_unpublished_plan_is_refused(self):
        folder = tempfile.mkdtemp(prefix="bvh-plan-")
        self.addCleanup(shutil.rmtree, folder, True)
        conn = state_schema.open_control(os.path.join(folder, "control.db"),
                                         create=True)
        self.addCleanup(conn.close)
        with self.assertRaises(Exception) as caught:
            plan_publish.dispatchable(conn, None, "PROJ-1")
        self.assertIn("plan", str(getattr(caught.exception, "code", "")).lower())


class Receipt(unittest.TestCase):

    def test_a_receipt_for_another_tree_is_refused(self):
        folder = tempfile.mkdtemp(prefix="bvh-receipt-")
        self.addCleanup(shutil.rmtree, folder, True)
        scene = os.path.join(folder, "scene.json")
        with open(scene, "w", encoding="utf-8", newline="\n") as handle:
            handle.write('{"mode": "issue", "receipts": [{"id": "R-1", '
                         '"tree_hash": "tree-head", "acceptance_item": '
                         '"row 16", "observed_tree_hash": "tree-other"}]}')
        code = receipt_store.scene(["--scene", scene])
        self.assertEqual(code, receipt_store.SCENE_REFUSED)


if __name__ == "__main__":
    unittest.main()
