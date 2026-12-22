#!/usr/bin/env python3
"""The interface freeze: one hash over the schema and the interfaces (4.9).

Wave 2 has twelve lanes and one schema. The freeze is the control: the schema
and the interface definitions carry one canonical hash, a change to them fails
CI unless a lead's change note names the new hash, and the hash is independent
of line endings so a CRLF checkout and an LF one agree (5.1 RUN-2/LED-3 row).

The tests build a throwaway tree so they never rewrite the repository's own
freeze file; one test checks the real file against the real tree, which is the
CI check.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interface_freeze as freeze  # noqa: E402


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Tree(unittest.TestCase):
    """A throwaway tree with the three parts and a freeze file."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-freeze-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for part in freeze.PARTS:
            target = self.tmp / part
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / part, target)
        self.freeze_path = self.tmp / freeze.FREEZE_RELATIVE

    def edit(self, part, text="\n# a change\n", mode="append"):
        path = self.tmp / part
        if mode == "append":
            path.write_text(path.read_text(encoding="utf-8") + text,
                            encoding="utf-8", newline="")
        return path

    def write_freeze(self):
        freeze.write_freeze(self.tmp, self.freeze_path)
        return json.loads(self.freeze_path.read_text(encoding="utf-8"))


class FingerprintTest(_Tree):
    def test_the_freeze_covers_the_schema_and_the_interfaces(self):
        self.assertIn("core/state_schema.py", freeze.PARTS)
        self.assertIn("core/interfaces.py", freeze.PARTS)
        self.assertIn("core/contract_suite.py", freeze.PARTS)

    def test_a_fingerprint_has_one_hash_per_part_and_one_combined(self):
        result = freeze.fingerprint(self.tmp)
        self.assertEqual(set(result["parts"]), set(freeze.PARTS))
        for value in result["parts"].values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")
        self.assertRegex(result["combined"], r"^[0-9a-f]{64}$")

    def test_crlf_and_lf_checkouts_give_one_hash(self):
        lf = (self.tmp / "core/interfaces.py").read_text(encoding="utf-8")
        lf = lf.replace("\r\n", "\n")
        (self.tmp / "core/interfaces.py").write_text(lf, encoding="utf-8", newline="")
        before = freeze.canonical_hash(self.tmp / "core/interfaces.py")
        (self.tmp / "core/interfaces.py").write_bytes(lf.replace("\n", "\r\n").encode("utf-8"))
        after = freeze.canonical_hash(self.tmp / "core/interfaces.py")
        self.assertEqual(before, after)

    def test_a_bom_does_not_change_the_hash(self):
        path = self.tmp / "core/contract_suite.py"
        body = path.read_text(encoding="utf-8")
        before = freeze.canonical_hash(path)
        path.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        self.assertEqual(before, freeze.canonical_hash(path))

    def test_one_changed_byte_changes_the_hash(self):
        path = self.tmp / "core/state_schema.py"
        body = path.read_text(encoding="utf-8")
        before = freeze.canonical_hash(path)
        path.write_text(body + " ", encoding="utf-8", newline="")
        self.assertNotEqual(before, freeze.canonical_hash(path))

    def test_a_missing_part_is_a_failure_not_an_empty_hash(self):
        (self.tmp / "core/interfaces.py").unlink()
        with self.assertRaises(freeze.FreezeRefused) as caught:
            freeze.fingerprint(self.tmp)
        self.assertEqual(caught.exception.code, "part_missing")
        self.assertIn("core/interfaces.py", str(caught.exception))


class CheckTest(_Tree):
    def test_the_frozen_tree_passes(self):
        self.write_freeze()
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.reason, "frozen")

    def test_a_change_without_a_note_fails_and_names_the_part(self):
        self.write_freeze()
        self.edit("core/interfaces.py")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "changed_without_note")
        self.assertIn("core/interfaces.py", result.detail)

    def test_a_change_with_a_matching_note_passes(self):
        self.write_freeze()
        self.edit("core/state_schema.py")
        note = freeze.add_note(self.tmp, self.freeze_path, reason="a column wave 2 "
                               "needs", lead="lead")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(result.reason.startswith("change_note"))
        self.assertEqual(result.note["reason"], "a column wave 2 needs")
        self.assertEqual(result.note["hash"], note["hash"])

    def test_a_note_for_an_earlier_hash_does_not_cover_a_later_change(self):
        self.write_freeze()
        self.edit("core/interfaces.py", "\n# first\n")
        freeze.add_note(self.tmp, self.freeze_path, reason="first", lead="lead")
        self.edit("core/interfaces.py", "\n# second\n")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "changed_without_note")

    def test_a_note_needs_a_reason_and_a_lead(self):
        self.write_freeze()
        self.edit("core/interfaces.py")
        for reason, lead in (("", "lead"), ("why", ""), ("   ", "lead")):
            with self.subTest(reason=reason, lead=lead):
                with self.assertRaises(freeze.FreezeRefused):
                    freeze.add_note(self.tmp, self.freeze_path, reason=reason,
                                    lead=lead)

    def test_a_missing_freeze_file_is_a_failure(self):
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_missing")

    def test_a_corrupt_freeze_file_is_a_failure(self):
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text("{", encoding="utf-8")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_unreadable")

    def test_a_freeze_file_of_the_wrong_shape_is_a_failure(self):
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text(json.dumps({"version": 1}), encoding="utf-8")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_unreadable")

    def test_a_missing_part_fails_even_with_a_freeze_file(self):
        self.write_freeze()
        (self.tmp / "core/contract_suite.py").unlink()
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "part_missing")

    def test_a_freeze_file_written_from_a_different_tree_fails(self):
        other = self.tmp / "other"
        other.mkdir()
        for part in freeze.PARTS:
            (other / part).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.tmp / part, other / part)
        freeze.write_freeze(other, self.freeze_path)
        self.edit("core/interfaces.py")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)


class CliTest(_Tree):
    def test_the_check_exits_zero_on_the_frozen_tree(self):
        self.write_freeze()
        self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path)]), 0)

    def test_the_check_exits_one_on_a_change(self):
        self.write_freeze()
        self.edit("core/interfaces.py")
        self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path)]), 1)

    def test_the_note_verb_appends_the_note(self):
        self.write_freeze()
        self.edit("core/interfaces.py")
        self.assertEqual(freeze.main(["--note", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path),
                                      "--reason", "a change", "--lead", "lead"]), 0)
        self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path)]), 0)

    def test_writing_refuses_a_corrupt_freeze_file(self):
        """Rewriting it would drop the notes it holds, so it refuses."""
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text("{", encoding="utf-8")
        with self.assertRaises(freeze.FreezeRefused):
            freeze.write_freeze(self.tmp, self.freeze_path)
        self.assertEqual(self.freeze_path.read_text(encoding="utf-8"), "{")

    def test_the_note_verb_refuses_a_reasonless_note(self):
        self.write_freeze()
        self.edit("core/interfaces.py")
        self.assertEqual(freeze.main(["--note", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path),
                                      "--reason", "", "--lead", "lead"]), 2)


class ShippedFreezeTest(unittest.TestCase):
    """The CI check itself: the repository's freeze file describes its tree."""

    def test_the_shipped_freeze_matches_the_shipped_tree(self):
        result = freeze.check(ROOT, ROOT / freeze.FREEZE_RELATIVE)
        self.assertTrue(result.ok,
                        f"{result.reason}: {result.detail}." 
                        " A change to the schema or the interfaces needs a change "
                        "note (docs/steps/S2.md, 'How a change note works').")

    def test_the_shipped_freeze_names_its_parts(self):
        data = json.loads((ROOT / freeze.FREEZE_RELATIVE).read_text(encoding="utf-8"))
        self.assertEqual(set(data["parts"]), set(freeze.PARTS))
        self.assertEqual(data["version"], freeze.VERSION)
        self.assertIsInstance(data["notes"], list)


if __name__ == "__main__":
    unittest.main()
