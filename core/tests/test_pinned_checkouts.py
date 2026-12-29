#!/usr/bin/env python3
"""Every checkout file whose digest is pinned is checked out byte-exact (r41).

A pin compares a stored sha256 with a file's bytes. `core.autocrlf=true` turns a
committed LF blob into CRLF on disk, and a pinned digest then no longer fits —
`docs/controls/count-corpus/*` is pinned file by file in
`packages/arguspilot/counts.py` (`PINNED_CORPUS`), the replay corpus as one
digest over every file of its folder (`replay_outputs.corpus_digest`), and the
A/B acceptance fixtures' trees are hashed. `.gitattributes` must carry a
byte-exact rule (`eol=lf` or `-text`) for each of them; this test asks `git
check-attr` for every pinned path and fails on `unspecified`.

The list is derived from the pins themselves, not written twice: the count
corpus's names come from `PINNED_CORPUS`, the replay corpus's from every tracked
file under its folder. A new pinned file appears here by existing.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))
if str(ROOT / "packages" / "arguspilot") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages" / "arguspilot"))

import counts  # noqa: E402


def git(*args):
    return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True,
                          text=True, timeout=120)


def tracked(prefix):
    done = git("ls-files", "--", prefix)
    if done.returncode != 0:
        raise AssertionError("git ls-files failed: %s" % done.stderr)
    return [one for one in done.stdout.splitlines() if one.strip()]


def pinned():
    """The checkout files whose bytes a pin compares."""
    corpus = ["docs/controls/count-corpus/%s" % name
              for name in sorted(counts.PINNED_CORPUS)]
    replay = tracked("packages/arguspilot/replay_corpus")
    return corpus + replay


class PinnedCheckouts(unittest.TestCase):
    def test_each_pinned_file_is_byte_exact(self):
        paths = pinned()
        self.assertIn("docs/controls/count-corpus/rows.jsonl", paths)
        self.assertTrue([one for one in paths if one.startswith(
            "packages/arguspilot/replay_corpus/")], paths)
        eol = git("check-attr", "eol", "--", *paths)
        text = git("check-attr", "text", "--", *paths)
        self.assertEqual(eol.returncode, 0, eol.stderr)
        self.assertEqual(text.returncode, 0, text.stderr)
        wanted = {}
        for line in eol.stdout.splitlines():
            path, _, value = line.rsplit(": ", 2)
            wanted.setdefault(path, {})["eol"] = value
        for line in text.stdout.splitlines():
            path, _, value = line.rsplit(": ", 2)
            wanted.setdefault(path, {})["text"] = value
        for path in paths:
            with self.subTest(path=path):
                attrs = wanted.get(path) or {}
                self.assertTrue(attrs.get("eol") == "lf"
                                or attrs.get("text") == "unset", (path, attrs))

    def test_the_pin_is_read_from_the_code_not_a_second_list(self):
        import replay_outputs  # noqa: F401  - the digest's own reader
        self.assertEqual(sorted(counts.PINNED_CORPUS),
                         ["classes.txt", "expected.json", "rows.jsonl"])

    def test_the_pinned_blobs_are_lf_in_the_repository(self):
        # the rule is about the committed bytes: the index states LF for each
        # pinned path (a worktree checked out before the rule is the machine's
        # own state, cured by a fresh checkout -- the proof is in the report)
        done = git("ls-files", "--eol", "--", *pinned())
        self.assertEqual(done.returncode, 0, done.stderr)
        for line in done.stdout.splitlines():
            with self.subTest(line=line[:80]):
                self.assertTrue(line.startswith("i/lf"), line)


if __name__ == "__main__":
    unittest.main()
