"""Each ported module records its argus-pilot source, and the cut modules are absent."""
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, SOURCE_SHA

PORTED = {
    "jira_plan.py": "src/jira_plan.py",
    "jira_intake.py": "src/jira_intake.py",
    "selected_set.py": "src/selected_set.py",
    "verify_board.py": "src/verify_board.py",
    "receipts/validate_receipt.py": "src/receipts/validate_receipt.py",
    "dispatch_gate.py": "src/dispatch_gate.py",
    "artifact_acceptance.py": "src/artifact_acceptance.py",
    "outbound_shape.py": "src/outbound_shape.py",
    "selftest_gate.py": "src/selftest_gate.py",
    "stubs/phi_scan.py": "src/stubs/phi_scan.py",
}

CUT_MODULES = {
    "convene_council.py", "council_classify.py", "council_packet.py",
    "disproof_verify.py", "arguspilot_lite.py", "native_bridge.py",
    "rebaseline_core.py",
}

# Files the plan says are never copied, and from which no string is taken.
RENAME_RECORDS = (
    "tools/apply_rename.py",
    "docs/oracle/rename_map.json",
    "docs/oracle/lift-manifest.json",
    "docs/oracle/lift-decisions.json",
)


class PortRecord(unittest.TestCase):
    def test_every_ported_module_records_the_source_sha(self):
        for rel, source_path in PORTED.items():
            path = PKG / rel
            self.assertTrue(path.is_file(), rel)
            text = path.read_text(encoding="utf-8")
            self.assertIn(SOURCE_SHA, text, rel)
            self.assertIn(f"source path: {source_path}", text, rel)

    def test_the_readme_records_the_source_sha(self):
        text = (PKG / "README.md").read_text(encoding="utf-8")
        self.assertIn(SOURCE_SHA, text)

    def test_no_cut_module_is_present(self):
        names = {p.name for p in PKG.rglob("*.py")}
        self.assertEqual(names & CUT_MODULES, set())
        self.assertFalse((PKG / "council").exists())

    def test_no_source_project_file_is_present(self):
        for name in ("pods", "tasks", "scripts", "real_tests.txt"):
            self.assertFalse((PKG / name).exists(), name)

    def test_the_rename_record_files_are_not_in_the_repository(self):
        for rel in RENAME_RECORDS:
            self.assertFalse((REPO_ROOT / rel).exists(), rel)
        self.assertFalse((REPO_ROOT / "docs" / "oracle").exists())


if __name__ == "__main__":
    unittest.main()
