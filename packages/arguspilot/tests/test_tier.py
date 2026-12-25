import json
"""COU-1: the materiality tier at admission and at merge, from the actual diff."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import run_module, import_package

import_package()
import tier  # noqa: E402


def write(folder, name, payload):
    path = Path(folder) / name
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


class Table(unittest.TestCase):
    def test_the_highest_row_wins(self):
        result = tier.admission("T2", {"blast_radius": "own_branch",
                                       "data": "shared_drive",
                                       "undo_hours": "<=2"})
        self.assertEqual(result["tier"], "T2")
        self.assertEqual(result["computed"], "T2")
        self.assertEqual(result["rows"]["data"], "T2")
        self.assertEqual(result["reasons"], [])

    def test_unknown_value_is_t3_for_that_row(self):
        result = tier.admission("T0", {"blast_radius": "a-new-thing",
                                       "data": "none", "undo_hours": "<=0.25"})
        self.assertEqual(result["tier"], "T3")
        self.assertEqual(result["rows"]["blast_radius"], "T3")
        self.assertTrue(any("a-new-thing" in reason for reason in result["reasons"]))

    def test_a_declared_tier_above_the_rows_is_not_lowered(self):
        result = tier.admission("T3", {"blast_radius": "own_branch",
                                       "data": "repo_code",
                                       "undo_hours": "<=2"})
        self.assertEqual(result["tier"], "T3")
        self.assertFalse(result["retiered"])


class PathTable(unittest.TestCase):
    """Ruling 3: one path table, and a project config may extend it, never shorten it."""

    def test_the_path_classes_are_one_ordered_table(self):
        self.assertIsInstance(tier.PATH_CLASSES, tuple)
        for entry in tier.PATH_CLASSES:
            self.assertEqual(len(entry), 2, entry)
            self.assertIn(entry[0], tier.TIERS)

    def test_a_project_config_may_extend_the_path_table_but_not_shorten_it(self):
        diff = {"paths": ["vendor/some_file.py"], "data": "repo_code",
                "undo_hours": "<=2"}
        self.assertEqual(tier.merge("T1", diff)["tier"], "T1")
        classes = tier.path_classes(
            {"extend": [{"tier": "T3", "pattern": r"(^|/)vendor/"}]})
        self.assertEqual(len(classes), len(tier.PATH_CLASSES_ALL) + 1)
        self.assertEqual(tier.merge("T1", diff, classes)["tier"], "T3")
        with self.assertRaises(tier.TierRefused) as caught:
            tier.path_classes({"replace": []})
        self.assertEqual(caught.exception.code, "tier_declaration_refused")
        self.assertIn("never replaces", caught.exception.detail)

    def test_a_config_can_raise_a_tier_but_never_lower_it(self):
        lowering = tier.path_classes({"extend": [{"tier": "T0", "pattern": ".*"}]})
        diff = {"paths": ["src/app.py"], "data": "none", "undo_hours": "<=0.25"}
        base = tier.merge("T0", diff)["tier"]
        lowered = tier.merge("T0", diff, lowering)["tier"]
        self.assertGreaterEqual(tier.TIER_RANK[lowered], tier.TIER_RANK[base])
        self.assertEqual(tier._path_tier("src/app.py", lowering), "T1")
        self.assertEqual(tier._path_tier("scratch/x.py", lowering), "T0")

    def test_the_data_and_undo_rows_are_stated_not_derived(self):
        result = tier.merge("T1", {"paths": ["src/app.py"],
                                   "data": "repo_code", "undo_hours": "<=2"})
        self.assertEqual(result["derived"], ["blast_radius"])
        self.assertEqual(result["stated"], ["data", "undo_hours"])

    def test_the_repository_gates_and_every_registry_module_are_t3(self):
        repo = Path(__file__).resolve().parents[3]
        names = [
            "core/dispatch_gate.py", "core/gate_base.py",
            "core/outbound_gate.py", "packages/arguspilot/bar/bar_evaluator.py",
            "core/merge_train.py", "core/seed_runner.py",
            "core/control_registry.py", "core/grant_register.py",
            "core/tests/fakes/x.py", "bitbucket-pipelines.yml",
            ".pre-commit-config.yaml", "conftest.py",
            "docs/baseline/baseline.json", "evals/ab/s2/manifest.json",
            ".gitattributes", "scripts/count_tests.py",
            "core/state_schema.py",
        ]
        for name in names:
            self.assertEqual(tier._path_tier(name), "T3", name)
        modules = set()
        for path in (repo / "docs" / "controls" / "registry").glob("*.json"):
            document = json.loads(path.read_text(encoding="utf-8"))
            modules.add(document["module"])
        self.assertTrue(modules)
        for module in sorted(modules):
            self.assertEqual(tier._path_tier(module), "T3", module)


class Merge(unittest.TestCase):
    def test_an_under_declared_plan_is_retiered_t3_at_merge(self):
        result = tier.merge("T1", {"paths": ["core/tests/test_merge_bar.py"],
                                   "data": "repo_code", "undo_hours": "<=2"})
        self.assertEqual(result["tier"], "T3")
        self.assertTrue(result["retiered"])
        self.assertEqual(result["declared"], "T1")

    def test_a_matching_diff_stays_at_its_tier(self):
        result = tier.merge("T1", {"paths": ["src/app.py"],
                                   "data": "repo_code", "undo_hours": "<=2"})
        self.assertEqual(result["tier"], "T1")
        self.assertFalse(result["retiered"])

    def test_an_unreadable_diff_is_t3_never_low(self):
        for payload in (b"", b"{\"paths\": [", b"[]", b"\xef\xbb\xbf"):
            with tempfile.TemporaryDirectory(prefix="tier-") as scratch:
                path = write(scratch, "diff.json", payload)
                result = tier.merge_path("T0", path)
                self.assertEqual(result["tier"], "T3", payload)
                self.assertTrue(result["unread"], payload)

    def test_a_foreign_declaration_field_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="tier-") as scratch:
            path = write(scratch, "decl.json",
                         {"blast_radius": "own_branch", "data": "repo_code",
                          "undo_hours": "<=2", "surprise": True})
            with self.assertRaises(tier.TierRefused) as caught:
                tier.admission_path("T1", path)
            self.assertEqual(caught.exception.code, "tier_declaration_refused")

    def test_a_diff_outside_the_repository_is_unknown_and_t3(self):
        result = tier.merge("T3", {"paths": ["/outside/the/repo.py"],
                                   "data": "none", "undo_hours": "<=0.25"})
        self.assertEqual(result["tier"], "T3")
        self.assertEqual(result["rows"]["blast_radius"], "T3")
        self.assertFalse(result["retiered"])
        self.assertTrue(any("outside the repository" in reason
                            for reason in result["reasons"]), result)


class Entry(unittest.TestCase):
    """The shipped CLI, in a subprocess, with its own scratch cwd."""

    def test_the_cli_computes_admission_and_merge(self):
        with tempfile.TemporaryDirectory(prefix="tier-cli-") as scratch:
            diff = write(scratch, "diff.json",
                         {"paths": ["core/tests/test_x.py"],
                          "data": "repo_code", "undo_hours": "<=2"})
            decl = write(scratch, "decl.json",
                         {"blast_radius": "gates", "data": "repo_code",
                          "undo_hours": "<=8"})
            run = run_module("tier.py", "merge", "--declared", "T1",
                             "--diff", diff)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["tier"], "T3")
            run = run_module("tier.py", "admission", "--declared", "T1",
                             "--declaration", decl)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["tier"], "T3")

    def test_an_empty_declaration_refuses_with_its_code(self):
        with tempfile.TemporaryDirectory(prefix="tier-cli-") as scratch:
            path = write(scratch, "empty.json", b"")
            run = run_module("tier.py", "admission", "--declared", "T1",
                             "--declaration", path)
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"], "tier_input_empty")

    def test_an_unreadable_diff_still_answers_t3(self):
        with tempfile.TemporaryDirectory(prefix="tier-cli-") as scratch:
            path = write(scratch, "half.json", b"{\"paths\": [")
            run = run_module("tier.py", "merge", "--declared", "T0",
                             "--diff", path)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            answer = json.loads(run.stdout)
            self.assertEqual(answer["tier"], "T3")
            self.assertTrue(answer["unread"])

    def test_the_shipped_fuzz_checks_the_rules_after_every_step(self):
        run = run_module("tier.py", "fuzz", "--seed", "17", "--count", "40")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertTrue(answer["ok"])
        self.assertGreaterEqual(answer["steps"], 40)


if __name__ == "__main__":
    unittest.main()
