#!/usr/bin/env python3
"""gov/release.py: the installed release compared with its manifest (S7a P1).

AC27 (the time of one comparison is recorded), the CTL-2 count sentence of table
5.1 row 665 (one readable file among unreadable ones fails, with the counts), the
revision check STO-1 R21/R22 refuses at start, and the shapes this module refuses
to read as an empty release.

Red without the code it guards: each case breaks one rule once and says what it
saw in the docstring; the timing case fails if the duration is not measured (a
zero is not a measurement), and the count case fails if an unreadable file is
dropped from the counts.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_release.py" -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import Clock  # noqa: E402

import release  # noqa: E402  (gov_kit put gov/ on the path)
import interfaces as ifc  # noqa: E402


class Room:
    """One release folder, its manifest and the authorized revision file."""

    def __init__(self, revision="r-1", files=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="gov-release-"))
        self.root = self.tmp / "release"
        self.root.mkdir(parents=True)
        self.files = dict(files if files is not None
                          else {"tick.py": "print('tick')\n",
                                "core.py": "X = 1\n"})
        self.revision = revision
        self.manifest = self.root / "release-manifest.json"
        self.manifest_body = self.write(revision, self.files)
        self.authorized = self.tmp / "authorized.json"
        self.authorize(revision)

    def write(self, revision, files):
        import hashlib
        hashes = {}
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            hashes[name] = hashlib.sha256(
                path.read_bytes()).hexdigest()
        body = {"schema": "bvh.release.manifest/1", "revision": revision,
                "installed_at": "2026-12-24T00:00:00+00:00",
                "source": "repo@" + revision, "files": hashes}
        self.manifest.write_text(json.dumps(body, indent=2), encoding="utf-8")
        self.files = dict(files)
        return body

    def authorize(self, revision):
        self.authorized.write_text(json.dumps({"revision": revision}),
                                   encoding="utf-8")

    def close(self):
        gov_kit.force_remove(self.tmp)


class Base(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.addCleanup(self.room.close)

    def compare(self, **kwargs):
        manifest = release.read_manifest(str(self.room.manifest))
        return release.compare(manifest, str(self.room.root), **kwargs)


class Compare(Base):
    """AC27 and the counts: a comparison that is measured, and complete."""

    def test_one_comparison_time_is_recorded(self):
        """Red when the duration is not measured: `elapsed_ns` would be 0."""
        clock = Clock("2026-12-24T12:00:00+00:00")
        result = self.compare(at=clock())
        self.assertTrue(result.ok, result)
        self.assertEqual(result.counts,
                         {"found": 2, "read": 2, "failed": 0})
        self.assertGreater(result.elapsed_ns, 0,
                           "a comparison with no measured duration is not one")
        self.assertEqual(result.at, clock())
        self.assertTrue(result.at.endswith("+00:00"),
                        "the comparison's time is zoned UTC: %r" % result.at)
        self.assertEqual(result.changed, ())
        self.assertEqual(result.missing, ())

    def test_one_readable_file_among_unreadable_fails(self):
        """Row 665's count sentence: found, read, failed — read < found fails.

        Red when the unreadable file is left out of the counts: the compare would
        report one of one read and pass.
        """
        (self.room.root / "core.py").unlink()
        result = self.compare()
        self.assertFalse(result.ok)
        self.assertEqual(result.counts["found"], 2)
        self.assertEqual(result.counts["read"], 1)
        self.assertEqual(result.counts["failed"], 1)
        self.assertEqual(result.missing, ("core.py",))

    def test_a_changed_file_is_not_a_pass(self):
        """Red when only existence is compared: the hash decides, not the name."""
        (self.room.root / "tick.py").write_text("print('other')\n",
                                                encoding="utf-8")
        result = self.compare()
        self.assertFalse(result.ok)
        self.assertEqual(result.changed, ("tick.py",))

    def test_an_unreadable_manifest_refuses_and_never_reads_as_empty(self):
        self.room.manifest.write_text("{not json", encoding="utf-8")
        exc = gov_kit.refused(self, release.read_manifest,
                              ifc.SCHEMA_REFUSED, str(self.room.manifest))
        self.assertIn("not JSON", str(exc))

    def test_an_empty_manifest_compares_nothing_and_is_refused(self):
        self.room.manifest.write_text(json.dumps({
            "schema": "bvh.release.manifest/1", "revision": "r-1",
            "installed_at": "2026-12-24T00:00:00+00:00", "source": "x",
            "files": {}}), encoding="utf-8")
        gov_kit.refused(self, release.read_manifest, ifc.SCHEMA_REFUSED,
                        str(self.room.manifest))

    def test_a_manifest_naming_a_path_outside_the_release_refuses(self):
        body = json.loads(self.room.manifest.read_text(encoding="utf-8"))
        body["files"]["../escape.py"] = "a" * 64
        self.room.manifest.write_text(json.dumps(body), encoding="utf-8")
        gov_kit.refused(self, release.read_manifest, ifc.SCHEMA_REFUSED,
                        str(self.room.manifest))

    def test_a_relative_release_folder_refuses(self):
        manifest = release.read_manifest(str(self.room.manifest))
        gov_kit.refused(self, release.compare, ifc.ARGUMENT_MISSING,
                        manifest, "release")


class Authorize(Base):
    """STO-1 R21/R22: another revision is refused at start, the same one passes."""

    def test_another_revision_is_refused_at_start(self):
        result = self.compare()
        authorized = release.read_authorized(str(self.room.authorized))
        self.assertEqual(authorized, self.room.revision)
        self.assertIs(release.authorize(result, authorized), result)
        self.room.authorize("r-2")
        gov_kit.refused(self, release.authorize, ifc.POLICY_REFUSED,
                        result, release.read_authorized(str(self.room.authorized)))

    def test_a_tag_is_compared_exactly(self):
        """A near match is a different revision (R21 names one value)."""
        result = self.compare()
        gov_kit.refused(self, release.authorize, ifc.POLICY_REFUSED,
                        result, result.revision[:-1])

    def test_an_authorized_file_without_a_revision_refuses(self):
        self.room.authorized.write_text("{}", encoding="utf-8")
        gov_kit.refused(self, release.read_authorized, ifc.SCHEMA_REFUSED,
                        str(self.room.authorized))


if __name__ == "__main__":
    unittest.main()
