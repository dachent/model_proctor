#!/usr/bin/env python3
"""The interface freeze: one hash per definition, one file per note.

Plan 4.9: the schema and the interfaces are frozen at S2-IF, hashed in CI, and a
post-freeze change needs a lead change note. The tests here show the parts a
reviewer has to be able to trust:

  * the units are definitions (a table, one vocabulary, one interface, one
    wire codec), not files;
  * two lanes that change different definitions compose with their own notes,
    while two changes to the same definition need a second note (E2);
  * a note with no reason, no lead, no time, no definitions or a hash that is
    neither the frozen nor the current one is refused by the check itself;
  * `--write` refuses while a freeze file exists;
  * the spool request, the answer and the snapshot with its STALE rule are
    inside the freeze (E3);
  * the hash is line-ending independent, and the one thing the check cannot
    stop is said plainly in `docs/steps/S2.md` (E4).

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

from typing import Sequence  # noqa: E402

import interface_freeze as freeze  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402


# The base the CLI uses; a test passes it so the note ledger is exercised on the
# shipped tree too (a shallow clone without the ref reports note_base_unknown).
DEFAULT_BASE = "origin/integration/s1"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Tree(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-freeze-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for part in freeze.PARTS:
            target = self.tmp / part
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / part, target)
        self.freeze_path = self.tmp / freeze.FREEZE_RELATIVE
        self.base = freeze.definitions(self.tmp)

    def write_freeze(self):
        return freeze.write_freeze(self.tmp, self.freeze_path)

    def patched(self, values):
        """Make the definitions what the test says (the tree is not re-read)."""
        return mock.patch.object(freeze, "definitions", lambda root: dict(values))


class DefinitionTest(_Tree):
    def test_there_is_one_definition_per_table(self):
        tables = {name for (kind, name) in state_schema.expected_signature()
                  if kind == "table"}
        named = {name.split(":", 1)[1] for name in self.base
                 if name.startswith("table:")}
        self.assertEqual(tables - {"sqlite_sequence"}, named)

    def test_there_is_one_definition_per_vocabulary_and_interface(self):
        for kind in state_schema.VOCABULARIES:
            self.assertIn("vocabulary:" + kind, self.base)
        for name in freeze.interfaces.INTERFACE_METHODS:
            self.assertIn("interface:" + name, self.base)

    def test_the_wire_formats_are_inside_the_freeze(self):
        for name in ("codec:spool-request", "codec:state-answer",
                     "codec:snapshot"):
            self.assertIn(name, self.base)

    def test_changing_the_stale_rule_changes_the_snapshot_codec(self):
        before = freeze._codec_definitions()["codec:snapshot"]
        with mock.patch.object(state_service, "STALE_AFTER_TICKS", 3):
            after = freeze._codec_definitions()["codec:snapshot"]
        self.assertNotEqual(before, after)

    def test_changing_the_identifier_shape_changes_the_spool_codec(self):
        before = freeze._codec_definitions()["codec:spool-request"]
        with mock.patch.object(state_service, "ID_PATTERN", __import__("re").compile(
                r"^[A-Za-z0-9]+$")):
            after = freeze._codec_definitions()["codec:spool-request"]
        self.assertNotEqual(before, after)

    def test_the_commands_are_in_the_freeze(self):
        for name in ("command:init", "command:reconcile", "command:next"):
            self.assertIn(name, self.base)

    def test_the_source_hash_is_line_ending_independent(self):
        path = self.tmp / "core/interfaces.py"
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        path.write_text(text, encoding="utf-8", newline="")
        before = freeze.canonical_hash(path)
        path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(before, freeze.canonical_hash(path))

    def test_a_bom_does_not_change_the_source_hash(self):
        path = self.tmp / "core/contract_suite.py"
        body = freeze.canonical_bytes(path)
        before = freeze.canonical_hash(path)
        path.write_bytes(b"\xef\xbb\xbf" + body)
        self.assertEqual(before, freeze.canonical_hash(path))

    def test_a_missing_source_file_is_refused(self):
        (self.tmp / "core/interfaces.py").unlink()
        with self.assertRaises(freeze.FreezeRefused) as caught:
            freeze.definitions(self.tmp)
        self.assertEqual(caught.exception.code, "part_missing")


class _FixtureRequest:
    """A fixture record, here only for its name in an annotation."""


class _FixtureAnswer:
    """A fixture record."""


class _FixtureProcess:
    """A fixture record."""


class _FixtureLease:
    """A fixture record."""


def _fixture_submit(self, request: _FixtureRequest) -> _FixtureAnswer:
    """The renderer's fixture: not the protocol, so it never moves."""


def _fixture_reclaim(self, lease_id: str,
                     live: Sequence[_FixtureProcess]) -> _FixtureLease:
    """The renderer's fixture."""


class StableTextTest(unittest.TestCase):
    """E4: the same tree hashes the same on 3.10 and 3.14, with stored values."""

    def test_the_annotation_renderer_matches_its_stored_text(self):
        from typing import Dict, List, Optional, Sequence
        stored = {
            Optional[str]: "Union[str,none]",
            Dict[str, int]: "dict[str,int]",
            List[int]: "list[int]",
            Sequence[str]: "Sequence[str]",
            str: "str",
            int: "int",
        }
        for annotation, expected in stored.items():
            with self.subTest(annotation=expected):
                self.assertEqual(freeze._annotation_name(annotation), expected)

    def test_the_signature_renderer_matches_its_stored_text(self):
        """Fixtures, not the live protocol: a signature change is the freeze's
        business (and needs a note), not this test's."""
        self.assertEqual(freeze._signature_text(_fixture_submit),
                         "(self,request:_FixtureRequest)->_FixtureAnswer")
        self.assertEqual(freeze._signature_text(_fixture_reclaim),
                         "(self,lease_id:str,"
                         "live:Sequence[_FixtureProcess])->_FixtureLease")

    def test_no_rendering_carries_a_version_dependent_spelling(self):
        for name, value in freeze.definitions(ROOT).items():
            self.assertNotIn("typing.", name + value)

    def test_the_stable_render_matches_stored_literals(self):
        """Stored literals, never the live tree.

        The shipped tree is checked by `ShippedFreezeTest` through `check()`,
        which applies the change notes; a package that adds a valid note must
        not turn this test red (B2). What is pinned here is the renderer itself:
        a spelling that changes between Python 3.10 and 3.14 shows up as a
        literal that no longer matches.
        """
        stored = (
            (None, "none"),
            (True, "true"),
            (False, "false"),
            (0, "0"),
            (1.5, "1.5"),
            ("x", "s:x"),
            (("a", 1), "[s:a,1]"),
            (["a", None], "[s:a,none]"),
            ({"b": 1, "a": "z"}, "{s:a=s:z,s:b=1}"),
        )
        for value, expected in stored:
            with self.subTest(value=expected):
                self.assertEqual(freeze._stable(value), expected)

    def test_a_record_renders_by_its_fields(self):
        self.assertEqual(
            freeze._stable(freeze.interfaces.StateAnswer("R", True, code="x")),
            "d:StateAnswer{s:answered_at=s:,s:code=s:x,s:ok=true,"
            "s:payload={},s:register_revision=none,s:request_id=s:R}")
        self.assertEqual(freeze._stable(freeze.definitions),
                         "fn:definitions")

    def test_the_shipped_tree_s_own_check_is_note_aware(self):
        """`check()` is the arbiter for the live tree, and it reads the notes."""
        result = freeze.check(ROOT, ROOT / freeze.FREEZE_RELATIVE,
                              base=DEFAULT_BASE)
        self.assertTrue(result.ok, f"{result.reason}: {result.detail}")


class PartRefusedTest(unittest.TestCase):
    """The parts the freeze hashes: one that is not UTF-8, one that cannot build."""

    def setUp(self):
        self.mod = freeze

    def test_a_part_that_is_not_utf8_is_refused_by_name(self):
        import tempfile, shutil
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp(prefix="bvh-freeze-part-"))
        try:
            (tmp / "core").mkdir(parents=True)
            (tmp / "core" / "interfaces.py").write_bytes(bytes([0xff, 0xfe]) + b" not utf-8")
            (tmp / "core" / "state_schema.py").write_text("", encoding="utf-8")
            (tmp / "core" / "contract_suite.py").write_text("", encoding="utf-8")
            freeze = self.mod
            with self.assertRaises(freeze.FreezeRefused) as caught:
                freeze._source_definitions(tmp)
            self.assertEqual(caught.exception.code, "part_not_utf8")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_signature_set_that_cannot_build_is_a_migration_failure(self):
        # `_table_definitions` is where the schema is built; a build that throws
        # is `migration_failed`, never an empty freeze.
        with mock.patch.object(state_schema, "expected_signature",
                               side_effect=RuntimeError("seeded")):
            with self.assertRaises(freeze.FreezeRefused) as caught:
                freeze.definitions(ROOT)
        self.assertEqual(caught.exception.code, "migration_failed")


class FreezeFileTest(_Tree):
    def test_the_initial_freeze_is_written_once(self):
        record = self.write_freeze()
        self.assertEqual(record["version"], freeze.VERSION)
        self.assertTrue(record["definitions"])
        with self.assertRaises(freeze.FreezeRefused) as caught:
            freeze.write_freeze(self.tmp, self.freeze_path)
        self.assertEqual(caught.exception.code, "freeze_exists")

    def test_a_corrupt_freeze_file_is_refused(self):
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text("{", encoding="utf-8")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_unreadable")

    def test_a_freeze_with_no_definitions_is_refused(self):
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text(json.dumps({"version": freeze.VERSION,
                                                "definitions": {}}),
                                    encoding="utf-8")
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_unreadable")

    def test_a_missing_freeze_file_is_a_failure(self):
        result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "freeze_missing")


class CheckTest(_Tree):
    def test_the_frozen_tree_passes(self):
        self.write_freeze()
        with self.patched(self.base):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.reason, "frozen")

    def test_a_change_without_a_note_names_the_definition(self):
        self.write_freeze()
        changed = dict(self.base)
        changed["table:events"] = sha("changed")
        with self.patched(changed):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "changed_without_note")
        self.assertIn("table:events", result.detail)

    def test_one_note_covers_its_definition(self):
        self.write_freeze()
        changed = dict(self.base)
        changed["table:events"] = sha("changed")
        with self.patched(changed):
            freeze.add_note(self.tmp, self.freeze_path, "a column wave 2 needs",
                            "lead", names=["table:events"])
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.reason, "change_note:1")

    def test_two_lanes_on_different_definitions_compose(self):
        """E2: two notes, one file each, neither lane's note covering the other."""
        self.write_freeze()
        lane_a = dict(self.base)
        lane_a["table:events"] = sha("lane a")
        with self.patched(lane_a):
            freeze.add_note(self.tmp, self.freeze_path, "lane a: a table",
                            "lead", names=["table:events"])
        lane_b = dict(lane_a)
        lane_b["interface:CodeHost"] = sha("lane b")
        with self.patched(lane_b):
            freeze.add_note(self.tmp, self.freeze_path, "lane b: an interface",
                            "lead", names=["interface:CodeHost"])
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.reason, "change_note:2")

    def test_two_changes_to_one_definition_need_a_second_note(self):
        """E2: the first note does not cover the second change."""
        self.write_freeze()
        first = dict(self.base)
        first["table:events"] = sha("first")
        with self.patched(first):
            freeze.add_note(self.tmp, self.freeze_path, "first change", "lead",
                            names=["table:events"])
        second = dict(first)
        second["table:events"] = sha("second")
        with self.patched(second):
            result = freeze.check(self.tmp, self.freeze_path)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "changed_without_note")
            self.assertIn("table:events", result.detail)
            freeze.add_note(self.tmp, self.freeze_path, "second change", "lead",
                            names=["table:events"])
            again = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(again.ok, again.reason)

    def test_a_source_only_edit_needs_no_note(self):
        """A comment changes no gated definition, which is the design."""
        self.write_freeze()
        changed = dict(self.base)
        changed["source:core/interfaces.py"] = sha("comment")
        with self.patched(changed):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(result.ok, result.reason)

    def test_an_unchanged_definition_is_covered_without_a_note(self):
        self.write_freeze()
        with self.patched(self.base):
            self.assertTrue(freeze.check(self.tmp, self.freeze_path).ok)

    def test_a_note_naming_no_change_is_refused(self):
        self.write_freeze()
        with self.patched(self.base):
            with self.assertRaises(freeze.FreezeRefused) as caught:
                freeze.add_note(self.tmp, self.freeze_path, "nothing changed",
                                "lead", names=["table:events"])
        self.assertEqual(caught.exception.code, "note_names_no_change")

    def test_a_note_for_an_unknown_definition_is_refused(self):
        self.write_freeze()
        with self.patched(self.base):
            with self.assertRaises(freeze.FreezeRefused) as caught:
                freeze.add_note(self.tmp, self.freeze_path, "x", "lead",
                                names=["table:no-such"])
        self.assertEqual(caught.exception.code, "note_unknown_definition")


class NoteValidationTest(_Tree):
    def write_note(self, body, name="0001-bad.json"):
        directory = freeze.notes_dir(self.freeze_path)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(body if isinstance(body, str) else json.dumps(body),
                        encoding="utf-8")
        return path

    def changed(self):
        values = dict(self.base)
        values["table:events"] = sha("changed")
        return values

    def test_a_note_without_a_reason_is_refused_by_the_check(self):
        self.write_freeze()
        self.write_note({"definitions": {"table:events": sha("changed")},
                         "lead": "lead", "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "note_reason_missing")

    def test_a_note_without_a_lead_is_refused_by_the_check(self):
        self.write_freeze()
        self.write_note({"definitions": {"table:events": sha("changed")},
                         "reason": "why", "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_lead_missing")

    def test_a_note_without_a_time_is_refused_by_the_check(self):
        self.write_freeze()
        self.write_note({"definitions": {"table:events": sha("changed")},
                         "reason": "why", "lead": "lead"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_time_missing")

    def test_a_note_without_definitions_is_refused_by_the_check(self):
        self.write_freeze()
        self.write_note({"definitions": {}, "reason": "why", "lead": "lead",
                         "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_definitions_missing")

    def test_a_note_that_is_not_an_object_is_refused(self):
        self.write_freeze()
        self.write_note(["not", "a", "note"])
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_invalid")

    def test_a_note_naming_an_older_hash_does_not_cover(self):
        self.write_freeze()
        older = {"table:events": sha("older")}
        self.write_note({"definitions": older, "hash": freeze.combined(older),
                         "reason": "why", "lead": "lead",
                         "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "changed_without_note")
        self.assertIn("table:events", result.detail)

    def test_a_note_whose_combined_hash_is_not_its_definitions_is_refused(self):
        """E3: the check refuses it, not only --note."""
        self.write_freeze()
        self.write_note({"definitions": {"table:events": sha("changed")},
                         "hash": "garbage", "reason": "why", "lead": "lead",
                         "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_hash_mismatch")

    def test_a_note_without_its_combined_hash_is_refused(self):
        self.write_freeze()
        self.write_note({"definitions": {"table:events": sha("changed")},
                         "reason": "why", "lead": "lead",
                         "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_hash_missing")

    def test_a_note_naming_a_definition_that_does_not_exist_is_refused(self):
        self.write_freeze()
        named = {"table:events": sha("changed"), "table:nope": sha("x")}
        self.write_note({"definitions": named, "hash": freeze.combined(named),
                         "reason": "why", "lead": "lead",
                         "at": "2026-12-21T00:00:00"})
        with self.patched(self.changed()):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_unknown_definition")


class RemovalTest(_Tree):
    """E1: a removed or renamed definition needs a note too."""

    def test_a_removed_definition_needs_a_note(self):
        self.write_freeze()
        values = dict(self.base)
        del values["table:waivers"]
        with self.patched(values):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "changed_without_note")
        self.assertIn("table:waivers", result.detail)
        with self.patched(values):
            freeze.add_note(self.tmp, self.freeze_path, "waivers folded in",
                            "lead")
            again = freeze.check(self.tmp, self.freeze_path)
        self.assertTrue(again.ok, again.reason)
        self.assertEqual(again.removed, ("table:waivers",))

    def test_a_note_that_names_a_removal_of_something_present_is_refused(self):
        self.write_freeze()
        named = {}
        self.write_note = None
        directory = freeze.notes_dir(self.freeze_path)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "0001-bad.json").write_text(json.dumps({
            "definitions": {"table:events": sha("changed")},
            "hash": freeze.combined({"table:events": sha("changed")}),
            "removed": ["table:events"], "reason": "why", "lead": "lead",
            "at": "2026-12-21T00:00:00"}), encoding="utf-8")
        values = dict(self.base)
        values["table:events"] = sha("changed")
        with self.patched(values):
            result = freeze.check(self.tmp, self.freeze_path)
        self.assertEqual(result.reason, "note_invalid")


class CliTest(_Tree):
    def test_check_exits_zero_on_a_frozen_tree(self):
        self.write_freeze()
        with self.patched(self.base):
            self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                          "--freeze", str(self.freeze_path)]), 0)

    def test_check_exits_one_on_a_change(self):
        self.write_freeze()
        values = dict(self.base)
        values["table:events"] = sha("changed")
        with self.patched(values):
            self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                          "--freeze", str(self.freeze_path)]), 1)

    def test_write_refuses_an_existing_freeze(self):
        self.write_freeze()
        self.assertEqual(freeze.main(["--write", "--root", str(self.tmp),
                                      "--freeze", str(self.freeze_path)]), 2)

    def test_note_refuses_a_reasonless_note(self):
        self.write_freeze()
        values = dict(self.base)
        values["table:events"] = sha("changed")
        with self.patched(values):
            self.assertEqual(freeze.main(["--note", "--root", str(self.tmp),
                                          "--freeze", str(self.freeze_path),
                                          "--reason", "", "--lead", "lead"]), 2)

    def test_note_writes_one_file_and_the_check_passes(self):
        self.write_freeze()
        values = dict(self.base)
        values["table:events"] = sha("changed")
        with self.patched(values):
            self.assertEqual(freeze.main(["--note", "--root", str(self.tmp),
                                          "--freeze", str(self.freeze_path),
                                          "--reason", "a column", "--lead",
                                          "lead"]), 0)
            self.assertEqual(freeze.main(["--check", "--root", str(self.tmp),
                                          "--freeze", str(self.freeze_path)]), 0)
        notes = list(freeze.notes_dir(self.freeze_path).glob("*.json"))
        self.assertEqual(len(notes), 1)


class ChangeNoteEndToEndTest(unittest.TestCase):
    """B2: a package with a valid note stays green, on a copy of the whole tree.

    This is the case that used to turn CI red: a lane adds a column (or a
    signature), writes the note the plan asks for, and every check it runs —
    `--check` and the suite in `core/tests` — must stay green. Each case runs in
    a subprocess, on a temporary copy, so the real tree is never touched and the
    freeze module in the copy is the one that decides.
    """

    def setUp(self):
        # One level only: a copy of a copy would edit an edit. The depth is the
        # only thing that skips these cases — a tree that already carries a
        # change note runs them too, which is the case that matters now.
        self.depth = int(os.environ.get("BVH_FREEZE_E2E_DEPTH", "0"))
        if self.depth >= 1:
            self.skipTest("already one level inside the end-to-end copy")

    def copy_tree(self):
        import subprocess
        temporary = Path(tempfile.mkdtemp(prefix="bvh-freeze-e2e-"))
        self.addCleanup(shutil.rmtree, temporary, ignore_errors=True)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(ROOT / "core", temporary / "core", ignore=ignore)
        for part in ("baseline", "steps"):
            shutil.copytree(ROOT / "docs" / part, temporary / "docs" / part,
                            ignore=ignore)
        self.subprocess = subprocess
        return temporary

    def run_cli(self, root, *args):
        result = self.subprocess.run(
            [sys.executable, "-B", str(root / "core" / "interface_freeze.py"),
             "--root", str(root), *args],
            capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    def run_suite(self, root):
        """The shipped freeze test, in the copy — the check CI runs.

        The whole module would re-run this class in the copy for every case
        (twelve copies of a twelve-copy test); the shipped-freeze test is the
        assertion that matters here, and it reads the copy's own freeze and
        notes, so a valid note keeps it green.
        """
        result = self.subprocess.run(
            [sys.executable, "-B", "-m", "unittest",
             "core.tests.test_interface_freeze.ShippedFreezeTest"],
            cwd=str(root), capture_output=True, text=True,
            env={**os.environ, "BVH_FREEZE_E2E_DEPTH": str(self.depth + 1)})
        return result.returncode, result.stderr[-1500:]

    def note_files(self, root):
        notes = root / "docs" / "baseline" / "interface-notes"
        return sorted(path.name for path in notes.glob("*.json"))

    def add_note_for(self, root, table, index):
        """One covering note for one table, so the tree carries one more."""
        self.edit(root, "core/state_schema.py",
                  "CREATE TABLE %s (" % table,
                  "CREATE TABLE %s (" % table + chr(10) +
                  "        note_%d TEXT," % index)
        code, out = self.run_cli(root, "--note", "--reason",
                                 "a note for %s" % table, "--lead", "lead",
                                 "--definition", "table:" + table)
        self.assertEqual(code, 0, out)

    def edit(self, root, relative, before, after):
        path = root / relative
        text = path.read_text(encoding="utf-8")
        self.assertIn(before, text)
        path.write_text(text.replace(before, after, 1), encoding="utf-8")

    def test_a_column_with_a_valid_note_keeps_the_check_and_the_suite_green(self):
        root = self.copy_tree()
        self.edit(root, "core/state_schema.py", "        met_evidence TEXT,",
                  "        met_evidence TEXT,\n        extra_column TEXT,")
        code, out = self.run_cli(root, "--check")
        self.assertEqual(code, 1, out)
        self.assertIn("changed_without_note", out)
        notes = self.note_files(root)
        before = len(notes)
        code, out = self.run_cli(root, "--note", "--reason",
                                 "wave 2 needs one more column", "--lead",
                                 "lead")
        self.assertEqual(code, 0, out)
        # The test counts the notes it found and expects exactly one more; it
        # never assumes how many were there (B1: a lane's own note must not turn
        # CI red, whether the tree carried none or five).
        self.assertEqual(len(self.note_files(root)), before + 1)
        code, out = self.run_cli(root, "--check")
        self.assertEqual(code, 0, out)
        self.assertNotIn("changed_without_note", out)
        self.assertIn("change_note:", out)
        code, out = self.run_suite(root)
        self.assertEqual(
                    code, 0,
                    "the suite failed with a valid note:\n" + out)

    def test_a_signature_change_with_a_valid_note_keeps_both_green(self):
        root = self.copy_tree()
        self.edit(root, "core/interfaces.py",
                  "    def read_head(self, ref: str) -> str:",
                  "    def read_head(self, ref: str, *, pinned: bool = False) "
                  "-> str:")
        code, out = self.run_cli(root, "--check")
        self.assertEqual(code, 1, out)
        self.assertIn("interface:CodeHost", out)
        code, out = self.run_cli(root, "--note", "--reason",
                                 "the head read takes a pin", "--lead", "lead")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.run_cli(root, "--check")[0], 0)
        code, out = self.run_suite(root)
        self.assertEqual(
                    code, 0,
                    "the suite failed with a valid note:\n" + out)
    def add_column(self, root, table, column):
        self.edit(root, "core/state_schema.py", "CREATE TABLE %s (" % table,
                  "CREATE TABLE %s (" % table + chr(10)
                  + "        %s TEXT," % column)

    def test_the_case_holds_with_zero_one_two_and_five_notes(self):
        """B1/D: the number of notes must not matter, and the check still runs.

        One copy, four counts. Each round adds the notes the count needs (each
        for a table of its own), runs the column case on a table of its own, and
        — **with the notes still in the tree** — asserts `--check` green and runs
        the shipped freeze test class in the copy. The tree is put back between
        rounds, the notes of the earlier rounds stay, and the copy starts with
        the repository's own note. All of `core/tests` for the same four counts
        is `b1_notes_proof.py` in the lane's scratch.
        """
        note_tables = ("missions", "plans", "runs", "attempts", "backups")
        case_tables = ("hold_predicates", "waivers", "anchors", "incidents",
                       "leases")
        root = self.copy_tree()
        notes_dir = root / "docs" / "baseline" / "interface-notes"
        kept = set(self.note_files(root))
        used = 0
        state = root / "core" / "state_schema.py"
        original = state.read_text(encoding="utf-8")
        try:
            for round_no, count in enumerate((0, 1, 2, 5)):
                with self.subTest(notes=count):
                    start = len(self.note_files(root))
                    already = used
                    while used < count:
                        self.add_note_for(root, note_tables[used], used)
                        used += 1
                    self.assertEqual(len(self.note_files(root)),
                                     start + (used - already),
                                     "the notes of the earlier rounds stay")
                    self.add_column(root, case_tables[round_no],
                                    "note_case_%d" % round_no)
                    before = len(self.note_files(root))
                    code, out = self.run_cli(root, "--note", "--reason",
                                             "the column the case adds",
                                             "--lead", "lead")
                    self.assertEqual(code, 0, out)
                    self.assertEqual(len(self.note_files(root)), before + 1)
                    # with the notes still there: the check is green, and so is
                    # the freeze suite the CI runs
                    code, out = self.run_cli(root, "--check")
                    self.assertEqual(code, 0, out)
                    self.assertNotIn("changed_without_note", out)
                    result = json.loads(out)
                    # the count in the reason is the number of notes it used,
                    # and the note just written is one of them: a number typed
                    # into the test (PR #151's blocker) cannot satisfy this at
                    # every count
                    self.assertEqual(result["reason"],
                                     "change_note:%d" % len(result["covered_by"]))
                    self.assertTrue(result["covered_by"])
                    self.assertTrue(any(path.endswith(
                        self.note_files(root)[-1]) for path in
                        result["covered_by"]), result["covered_by"])
                    code, out = self.run_suite(root)
                    self.assertEqual(code, 0,
                                     "%d note(s): the freeze suite failed:"
                                     % count + chr(10) + out)
            # back to the tree the copy started from, with only its own notes
            state.write_text(original, encoding="utf-8")
            for path in notes_dir.glob("*.json"):
                if path.name not in kept:
                    path.unlink()
        finally:
            state.write_text(original, encoding="utf-8")

    def test_a_comment_only_edit_needs_no_note(self):
        """`frozen` in a tree with no note, `change_note:N` in one that has them:
        both say the edit moved no definition, and that is the point."""
        root = self.copy_tree()
        notes = root / "docs" / "baseline" / "interface-notes"
        before = len(list(notes.glob("*.json"))) if notes.is_dir() else 0
        self.edit(root, "core/interfaces.py", "# The interfaces.",
                  "# The interfaces, spelled out.")
        code, out = self.run_cli(root, "--check")
        self.assertEqual(code, 0, out)
        self.assertNotIn("changed_without_note", out)
        self.assertTrue("frozen" in out or "change_note:" in out, out)
        after = len(list(notes.glob("*.json"))) if notes.is_dir() else 0
        self.assertEqual(after, before, "a comment-only edit wrote a note")


class NoteAgainstBaseTest(_Tree):
    """B: a PR may add a note; it may not delete or rewrite one its base has."""

    def setUp(self):
        super().setUp()
        # the copy runs its own freeze module, so an edit in the copy is seen
        for name in ("interface_freeze.py", "state_service.py"):
            shutil.copyfile(ROOT / "core" / name, self.tmp / "core" / name)

    def write_note(self, root, reason="the base's change"):
        """A valid note for one definition at its current hash."""
        current = freeze.definitions(root)
        named = {"table:events": current["table:events"]}
        note = {"hash": freeze.combined(named), "definitions": named,
                "removed": [], "reason": reason, "lead": "lead",
                "at": "2026-12-22T00:00:00", "consumer_tests": []}
        directory = freeze.notes_dir(self.freeze_path)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "0001-the-base.json"
        path.write_text(json.dumps(note, indent=2, sort_keys=True) + chr(10),
                        encoding="utf-8")
        return path

    def edit(self, root, relative, before, after):
        path = root / relative
        text = path.read_text(encoding="utf-8")
        self.assertIn(before, text)
        path.write_text(text.replace(before, after, 1), encoding="utf-8")

    def git(self, root, *args):
        result = subprocess.run(["git", "-C", str(root), *args],
                                capture_output=True, text=True)
        return result.returncode, result.stdout

    def test_a_note_the_base_has_must_still_be_there(self):
        root = self.tmp
        code, _out = self.git(root, "init", "-q")
        if code != 0:
            self.skipTest("git is not available here")
        self.write_freeze()
        note = self.write_note(root)
        self.assertEqual(self.git(root, "add", "-A")[0], 0)
        self.assertEqual(self.git(
            root, "-c", "user.email=suite@example.invalid", "-c",
            "user.name=suite", "commit", "-qm", "the base")[0], 0)
        with self.patched(self.base):
            ok, reason, _detail = freeze.check_notes_against_base(
                root, self.freeze_path, "HEAD")
            self.assertTrue(ok, reason)
        note.unlink()
        with self.patched(self.base):
            ok, reason, detail = freeze.check_notes_against_base(
                root, self.freeze_path, "HEAD")
            self.assertFalse(ok)
            self.assertEqual(reason, "note_removed")
            self.assertIn(note.name, detail)

    def test_a_corrected_reason_is_not_an_alteration(self):
        """The prose may be corrected; what the note froze may not."""
        root = self.tmp
        code, _out = self.git(root, "init", "-q")
        if code != 0:
            self.skipTest("git is not available here")
        self.write_freeze()
        note = self.write_note(root)
        self.assertEqual(self.git(root, "add", "-A")[0], 0)
        self.assertEqual(self.git(
            root, "-c", "user.email=suite@example.invalid", "-c",
            "user.name=suite", "commit", "-qm", "the base")[0], 0)
        data = json.loads(note.read_text(encoding="utf-8"))
        data["reason"] = "the right reason"
        note.write_text(json.dumps(data, indent=2, sort_keys=True)
                        + chr(10), encoding="utf-8")
        ok, reason, _detail = freeze.check_notes_against_base(
            root, self.freeze_path, "HEAD")
        self.assertTrue(ok, reason)

    def test_an_altered_note_is_refused(self):
        root = self.tmp
        code, _out = self.git(root, "init", "-q")
        if code != 0:
            self.skipTest("git is not available here")
        self.write_freeze()
        note = self.write_note(root)
        self.assertEqual(self.git(root, "add", "-A")[0], 0)
        self.assertEqual(self.git(
            root, "-c", "user.email=suite@example.invalid", "-c",
            "user.name=suite", "commit", "-qm", "the base")[0], 0)
        data = json.loads(note.read_text(encoding="utf-8"))
        data["definitions"] = {"table:grants": "0" * 64}
        note.write_text(json.dumps(data, indent=2, sort_keys=True)
                        + chr(10), encoding="utf-8")
        ok, reason, detail = freeze.check_notes_against_base(
            root, self.freeze_path, "HEAD")
        self.assertFalse(ok)
        self.assertEqual(reason, "note_altered")
        self.assertIn(note.name, detail)

    def committed(self, root):
        """A git repo whose HEAD holds the freeze, the note and the parts."""
        code, _out = self.git(root, "init", "-q")
        if code != 0:
            self.skipTest("git is not available here")
        self.write_freeze()
        note = self.write_note(root)
        self.assertEqual(self.git(root, "add", "-A")[0], 0)
        self.assertEqual(self.git(
            root, "-c", "user.email=suite@example.invalid", "-c",
            "user.name=suite", "commit", "-qm", "the base")[0], 0)
        return note

    def cli(self, root, *args):
        result = subprocess.run(
            [sys.executable, "-B", "core/interface_freeze.py",
             "--root", str(root), "--freeze", str(self.freeze_path), *args],
            cwd=str(root), capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    def assert_refused_through_check(self, root, code):
        with self.patched(self.base):
            result = freeze.check(root, self.freeze_path, base="HEAD")
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, code, result.detail)
        exit_code, out = self.cli(root, "--check", "--base", "HEAD")
        self.assertEqual(exit_code, 1, out)
        self.assertIn(code, out)

    def test_check_refuses_a_deleted_note(self):
        root = self.tmp
        note = self.committed(root)
        note.unlink()
        self.assert_refused_through_check(root, "note_removed")

    def test_check_refuses_a_renamed_note(self):
        root = self.tmp
        note = self.committed(root)
        note.rename(note.with_name("20261222030417-a-new-name.json"))
        self.assert_refused_through_check(root, "note_removed")

    def test_check_refuses_an_altered_note(self):
        root = self.tmp
        note = self.committed(root)
        data = json.loads(note.read_text(encoding="utf-8"))
        data["definitions"] = {"table:grants": "0" * 64}
        note.write_text(json.dumps(data, indent=2, sort_keys=True)
                        + chr(10), encoding="utf-8")
        self.assert_refused_through_check(root, "note_altered")

    def test_check_compares_with_the_merge_base_not_the_ref_tip(self):
        """A lane behind the tip: the tip holds a note this lane has not got."""
        root = self.tmp
        self.committed(root)
        self.assertEqual(self.git(root, "checkout", "-q", "-b", "tip")[0], 0)
        self.edit(root, "core/state_schema.py", "CREATE TABLE runs (",
                  "CREATE TABLE runs (" + chr(10) + "        later TEXT,")
        code, _out = self.cli(root, "--note", "--reason", "another lane",
                              "--lead", "l")
        self.assertEqual(code, 0)
        self.assertEqual(self.git(root, "add", "-A")[0], 0)
        self.assertEqual(self.git(
            root, "-c", "user.email=suite@example.invalid", "-c",
            "user.name=suite", "commit", "-qm", "the tip")[0], 0)
        self.assertEqual(self.git(root, "checkout", "-q", "-")[0], 0)
        # the tip holds a note this lane has not got, and the lane's HEAD is an
        # ancestor of the tip: comparing with the tip would read the lane's own
        # tree as having deleted it. The merge base is this lane's HEAD, so the
        # check passes — and the tip really does hold one note more.
        at_base, _reason = freeze.notes_at_base(root, "tip")
        self.assertEqual(len(at_base), 1)
        with self.patched(self.base):
            at_merge = freeze.check(root, self.freeze_path, base="tip")
        self.assertTrue(at_merge.ok, at_merge.reason)
        with self.patched(self.base):
            at_head = freeze.check(root, self.freeze_path, base="HEAD")
        self.assertTrue(at_head.ok, at_head.reason)

    def test_check_says_when_the_base_cannot_be_read(self):
        root = self.tmp
        self.write_freeze()
        self.write_note(root)
        with self.patched(self.base):
            result = freeze.check(root, self.freeze_path, base="no-such-ref")
        self.assertTrue(result.ok)
        self.assertIn("note_base_unknown", result.detail)
        exit_code, out = self.cli(root, "--check", "--base", "no-such-ref")
        self.assertEqual(exit_code, 0, out)
        self.assertIn("note_base_unknown", out)

    def test_a_base_that_cannot_be_read_says_so(self):
        root = self.tmp
        self.write_freeze()
        self.write_note(root)
        ok, reason, detail = freeze.check_notes_against_base(
            root, self.freeze_path, "no-such-ref")
        self.assertTrue(ok)
        self.assertEqual(reason, "note_base_unknown")
        self.assertIn("cannot be resolved", detail)
        ok, reason, _detail = freeze.check_notes_against_base(
            root, self.freeze_path, "")
        self.assertTrue(ok)
        self.assertEqual(reason, "note_base_unknown")


class NoteOrderTest(_Tree):
    """6: a note's name is its time, so name order must be write order."""

    T = "2026-12-22T12:42:46"

    def changed(self):
        values = dict(self.base)
        values["table:events"] = "a" * 64
        return self.patched(values)

    def wrong_note(self, root, at, value="b" * 64):
        directory = freeze.notes_dir(self.freeze_path)
        directory.mkdir(parents=True, exist_ok=True)
        note = {"hash": freeze.combined({"table:events": value}),
                "definitions": {"table:events": value}, "removed": [],
                "reason": "a note written out of order", "lead": "lead",
                "at": at, "consumer_tests": []}
        stamp = at.replace("-", "").replace(":", "").replace("T", "")
        path = directory / ("%s-wrong-%s.json" % (stamp, at.replace(":", "")))
        path.write_text(json.dumps(note, indent=2, sort_keys=True) + chr(10),
                        encoding="utf-8", newline=chr(10))
        return path

    def names(self):
        return [path.name for path in
                sorted(freeze.notes_dir(self.freeze_path).glob("*.json"))]

    def test_two_notes_in_one_second_keep_write_order(self):
        self.write_freeze()
        with self.changed():
            first = freeze.add_note(self.tmp, self.freeze_path, "one", "lead",
                                    at=self.T)
            second = freeze.add_note(self.tmp, self.freeze_path, "two", "lead",
                                     at=self.T)
        self.assertGreater(second["at"], first["at"])
        self.assertEqual(self.names()[-1], Path(second["_path"]).name)

    def test_three_notes_in_one_second_keep_write_order(self):
        self.write_freeze()
        stamps = []
        with self.changed():
            for index in range(3):
                note = freeze.add_note(self.tmp, self.freeze_path,
                                       "note %d" % index, "lead", at=self.T)
                stamps.append(note["at"])
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 3)

    def test_a_note_in_the_future_is_still_earlier_than_the_new_one(self):
        self.write_freeze()
        ahead = "2027-01-01T00:00:00"
        self.wrong_note(self.tmp, ahead)
        with self.changed():
            note = freeze.add_note(self.tmp, self.freeze_path, "after it",
                                   "lead", at=self.T)
        self.assertGreater(note["at"], ahead)

    def test_microseconds_do_not_share_a_stamp(self):
        """The lead's flake: `now` carries microseconds, the stamp does not.

        Five notes in the same second with .1, .7 and .999, then the next
        second, then the one after: each must get a later stamp than the last.
        """
        from datetime import datetime
        self.write_freeze()
        moments = [datetime(2026, 12, 22, 15, 14, 50, 100000),
                   datetime(2026, 12, 22, 15, 14, 50, 700000),
                   datetime(2026, 12, 22, 15, 14, 50, 999000),
                   datetime(2026, 12, 22, 15, 14, 51, 200000),
                   datetime(2026, 12, 22, 15, 14, 52, 900000)]
        stamps = []
        with self.changed():
            for moment in moments:
                note = freeze.add_note(self.tmp, self.freeze_path, "note",
                                       "lead", now=lambda m=moment: m)
                stamps.append(note["at"])
        self.assertEqual(stamps, sorted(stamps), stamps)
        self.assertEqual(len(set(stamps)), len(moments), stamps)
        self.assertEqual(stamps[:3], ["2026-12-22T15:14:50",
                                      "2026-12-22T15:14:51",
                                      "2026-12-22T15:14:52"])
        self.assertEqual(stamps[3:], ["2026-12-22T15:14:53",
                                      "2026-12-22T15:14:54"])

    def test_the_newest_written_always_wins_twenty_times(self):
        self.write_freeze()
        with self.changed():
            for _round in range(20):
                with self.subTest(order="right then wrong"):
                    self.wrong_note(self.tmp, self.T)
                    freeze.add_note(self.tmp, self.freeze_path, "right",
                                    "lead", at=self.T)
                    self.assertTrue(
                        freeze.check(self.tmp, self.freeze_path).ok,
                        "a note written later did not win")
                with self.subTest(order="wrong then right"):
                    freeze.add_note(self.tmp, self.freeze_path, "right",
                                    "lead", at=self.T)
                    latest = max(freeze.load_notes(self.freeze_path),
                                 key=lambda note: note["at"])["at"]
                    self.wrong_note(self.tmp, self._plus(latest))
                    self.assertFalse(
                        freeze.check(self.tmp, self.freeze_path).ok,
                        "a note written later did not win")

    @staticmethod
    def _plus(stamp):
        from datetime import datetime, timedelta
        moment = datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
        return (moment + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")


class ShippedFreezeTest(unittest.TestCase):
    """The CI check itself: the repository's freeze describes its tree."""

    def test_the_shipped_freeze_matches_the_shipped_tree(self):
        result = freeze.check(ROOT, ROOT / freeze.FREEZE_RELATIVE,
                              base=DEFAULT_BASE)
        self.assertTrue(result.ok,
                        f"{result.reason}: {result.detail}. A change to the "
                        "schema or an interface needs a change note "
                        "(docs/steps/S2.md, 'How a change note works').")

    def test_the_shipped_freeze_names_its_definitions(self):
        data = json.loads((ROOT / freeze.FREEZE_RELATIVE).read_text(encoding="utf-8"))
        self.assertEqual(data["version"], freeze.VERSION)
        self.assertTrue(data["definitions"])
        self.assertIn("table:events", data["definitions"])
        self.assertIn("interface:CodeHost", data["definitions"])
        self.assertIn("codec:snapshot", data["definitions"])

    def test_the_shipped_notes_are_valid(self):
        notes = freeze.load_notes(ROOT / freeze.FREEZE_RELATIVE)
        self.assertIsInstance(notes, list)

    def test_the_document_says_what_the_check_cannot_stop(self):
        doc = (ROOT / "docs" / "steps" / "S2.md").read_text(encoding="utf-8")
        self.assertIn("cannot stop", doc)
        self.assertIn("interface-notes", doc)


if __name__ == "__main__":
    unittest.main()
