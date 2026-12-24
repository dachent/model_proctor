"""P02: the brief on disk and the argv wrappers (RUN-2, LED-3, AUT-2, 5 #56).

The fixtures carry a hand-written body in three byte shapes — plain, BOM'd and
CRLF — so the digest rule is exercised on real bytes, never on this machine's
idea of them.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, import_package

import_package()
import brief  # noqa: E402
import interface_freeze  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "brief"
TEXT = (FIXTURES / "body.md").read_text(encoding="utf-8")
HEADER = ("# brief 0123456789abcdef\n"
          "schema: bvh.brief/1\n"
          "session: relay-one\n"
          "output: report.json\n"
          "limits: timeout_s=600\n"
          "\n")


def shapes(folder):
    """One brief in three byte shapes; the fixtures keep no line endings of their own."""
    folder = Path(folder)
    document = HEADER + TEXT
    plain = folder / "plain.md"
    plain.write_bytes(document.encode("utf-8"))
    bom = folder / "bom.md"
    bom.write_bytes(brief.BOM + document.encode("utf-8"))
    crlf = folder / "crlf.md"
    crlf.write_bytes(document.replace("\n", "\r\n").encode("utf-8"))
    return plain, bom, crlf



def cli(*args):
    with tempfile.TemporaryDirectory(prefix="brief-cli-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(PKG / "brief.py"), *args],
                              cwd=scratch, env=env, capture_output=True,
                              text=True, timeout=120)


class Wrapper(unittest.TestCase):
    # 5 #56: a BOM, a batch file, and 8191 characters are each refused before a
    # spawn. No docstring: core/seed_runner.py reads the verdict from the line
    # that carries the method name, and unittest prints a docstring in its place.
    def test_bom_cmd_and_8191_characters(self):
        with tempfile.TemporaryDirectory(prefix="brief-wrap-") as tmp:
            written = brief.write(TEXT, tmp, session_id="relay-one",
                                  output_file="report.json",
                                  limits={"timeout_s": 600})
            raw = written.path.read_bytes()
            self.assertFalse(raw.startswith(brief.BOM), "the brief carries a BOM")
            self.assertNotIn(b"\r\n", raw, "the brief was written with CRLF")

            # A BOM'd input is read and stripped: same body, same digest.
            plain, bom, _crlf = shapes(tmp)
            from_bom = brief.read(bom)
            from_plain = brief.read(plain)
            self.assertEqual(from_bom["body"], from_plain["body"])
            self.assertEqual(from_bom["digest"], from_plain["digest"])

            # A batch file is not handed to CreateProcess unnamed.
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.argv(r"scripts\run.cmd", ["--suite", "core/tests"])
            self.assertEqual(caught.exception.code, "cmd_target_refused")
            built = brief.argv("run.bat", ["x"], shell_form=True)
            self.assertEqual(built[:3], ["cmd.exe", "/c", "run.bat"])
            self.assertEqual(built[3], "x")

            # The window: 8190 characters fit, 8191 is refused and not echoed.
            self.assertEqual(len(brief.argv("python.exe", ["a" * 8190][0:])[1]),
                             8190)
            long_text = "b" * 8191
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.argv("python.exe", [long_text])
            self.assertEqual(caught.exception.code, "argv_too_long")
            self.assertNotIn(long_text[:64], str(caught.exception))
            self.assertIn("8191", str(caught.exception))
            with self.assertRaises(brief.BriefRefused):
                brief.argv("python.exe", ["c" * 8192])

            done = cli("argv", "--target", "run.cmd")
            self.assertEqual(done.returncode, brief.EXIT_REFUSED, done.stdout)
            self.assertIn("cmd_target_refused", done.stdout)
            done = cli("argv", "--target", "run.cmd", "--shell-form")
            self.assertEqual(done.returncode, brief.EXIT_OK, done.stdout)
            self.assertTrue(done.stdout.strip().startswith("cmd.exe /c"))


class Digest(unittest.TestCase):
    def test_a_long_brief_arrives_whole_with_digest_output_and_limits(self):
        body = "\n".join(f"step {n}: do the thing and record it"
                         for n in range(1, 201))
        with tempfile.TemporaryDirectory(prefix="brief-long-") as tmp:
            written = brief.write(body, tmp, session_id="session_A7",
                                  output_file="report.json",
                                  limits={"timeout_s": 600, "max_output_bytes": 4096})
            read_back = brief.read(written.path)
            self.assertEqual(read_back["session_id"], "session_A7")
            self.assertEqual(read_back["output"], "report.json")
            self.assertEqual(read_back["limits"],
                             {"timeout_s": "600", "max_output_bytes": "4096"})
            self.assertEqual(read_back["body"].rstrip("\n"), body)
            self.assertEqual(read_back["relay_id"], written.relay_id)
            # The digest is of the file the worker reads, through the frozen rule.
            self.assertEqual(written.digest,
                             interface_freeze.canonical_hash(written.path))
            self.assertEqual(brief.verify(written.path, written.digest),
                             written.digest)

    def test_crlf_and_lf_give_one_digest(self):
        with tempfile.TemporaryDirectory(prefix="brief-eol-") as tmp:
            plain, bom, crlf = shapes(tmp)
            plain_digest = brief.digest_of(plain)
            crlf_digest = brief.digest_of(crlf)
            bom_digest = brief.digest_of(bom)
            self.assertNotEqual(crlf.read_bytes(), plain.read_bytes())
            self.assertEqual(plain_digest, crlf_digest, "one brief, two digests")
            self.assertEqual(plain_digest, bom_digest, "a BOM changed the digest")
            # The rule is the frozen one, not a second implementation.
            self.assertEqual(plain_digest, interface_freeze.canonical_hash(plain))
            self.assertNotEqual(plain_digest,
                                __import__("hashlib").sha256(
                                    crlf.read_bytes()).hexdigest())

    def test_one_changed_byte_is_found(self):
        with tempfile.TemporaryDirectory(prefix="brief-byte-") as tmp:
            written = brief.write(TEXT, tmp, session_id="relay-one",
                                  output_file="report.json",
                                  limits={"timeout_s": 60})
            self.assertTrue(brief.matches(written.path, written.digest))
            raw = bytearray(written.path.read_bytes())
            index = raw.index(b"line 001")
            raw[index] = ord("L")
            written.path.write_bytes(bytes(raw))
            self.assertFalse(brief.matches(written.path, written.digest))
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.verify(written.path, written.digest)
            self.assertEqual(caught.exception.code, "brief_digest_mismatch")
            # The header still parses, so the fault is the byte, not the shape.
            self.assertEqual(brief.read(written.path)["session_id"], "relay-one")


class Identity(unittest.TestCase):
    def test_two_same_named_sessions_get_distinct_briefs(self):
        with tempfile.TemporaryDirectory(prefix="brief-ident-") as tmp:
            first = brief.write("the same body\n", tmp, session_id="session_1",
                                output_file="report.json",
                                limits={"timeout_s": 60}, name="lane-beta")
            second = brief.write("the same body\n", tmp, session_id="session_2",
                                 output_file="report.json",
                                 limits={"timeout_s": 60}, name="lane-beta")
            self.assertNotEqual(first.relay_id, second.relay_id)
            self.assertNotEqual(first.path, second.path)
            self.assertNotEqual(first.digest, second.digest)
            self.assertEqual(brief.read(first.path)["session_id"], "session_1")
            self.assertEqual(brief.read(second.path)["session_id"], "session_2")
            self.assertEqual(brief.read(first.path)["name"], "lane-beta")
            # Re-writing the same brief is the same brief, not a third one.
            again = brief.write("the same body\n", tmp, session_id="session_1",
                                output_file="report.json",
                                limits={"timeout_s": 60}, name="lane-beta")
            self.assertEqual(again.path, first.path)
            self.assertEqual(again.digest, first.digest)


class Parts(unittest.TestCase):
    # AUT-2 (a brief that does not say where its output goes or what bounds it
    # is not a brief) and the two refusals a caller meets. No docstring: see
    # Wrapper above.
    def test_a_brief_without_its_parts_is_refused(self):
        self.assertEqual(brief.delivery("file"), "file")
        self.assertEqual(brief.delivery("stdin"), "stdin")
        with self.assertRaises(brief.BriefRefused) as caught:
            brief.delivery("argument")
        self.assertEqual(caught.exception.code, "brief_delivery_refused")
        # The refusal names why: the argv window, not a generic bad value.
        self.assertIn("8191", caught.exception.detail)
        with tempfile.TemporaryDirectory(prefix="brief-parts-") as tmp:
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.write(TEXT, tmp, session_id="s", output_file="",
                            limits={"timeout_s": 60})
            self.assertEqual(caught.exception.code, "brief_incomplete")
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.write(TEXT, tmp, session_id="s", output_file="r.json",
                            limits={})
            self.assertEqual(caught.exception.code, "brief_incomplete")
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.read(FIXTURES / "no-limits.md")
            self.assertEqual(caught.exception.code, "brief_incomplete")


if __name__ == "__main__":
    unittest.main()
