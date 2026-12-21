"""The root AGENTS.md is the one agent-instruction file and carries no merge-and-done status."""
import re
import unittest

from _support import REPO_ROOT

AGENTS = REPO_ROOT / "AGENTS.md"


class AgentsRules(unittest.TestCase):
    def setUp(self):
        self.text = AGENTS.read_text(encoding="utf-8")
        self.lines = self.text.splitlines()

    def test_no_status_joins_merge_and_done(self):
        self.assertNotIn("MERGED/DONE", self.text.upper().replace(" ", ""))
        offenders = [ln for ln in self.lines
                     if re.search(r"(?i)\bmerged\b", ln) and re.search(r"(?i)\bdone\b", ln)]
        self.assertEqual(offenders, [])

    def test_merge_wording_is_merged_pending_acceptance(self):
        self.assertIn("MERGED, pending acceptance", self.text)

    def test_there_is_no_second_agent_instruction_file(self):
        self.assertFalse((REPO_ROOT / "CLAUDE.md").exists())


if __name__ == "__main__":
    unittest.main()
