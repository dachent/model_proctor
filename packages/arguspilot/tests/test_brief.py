"""P02: the brief on disk and the argv it travels in (RUN-2, LED-3, AUT-2, 5 #56).

The byte shapes are built at run time: `core.autocrlf` rewrites a committed LF
fixture on checkout, so a fixture that was meant to be the LF copy could arrive
as the CRLF one and the digest test would prove nothing.
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _resolved import same_path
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


def cli(*args, cwd=None):
    with tempfile.TemporaryDirectory(prefix="brief-cli-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(PKG / "brief.py"), *args],
                              cwd=str(cwd or scratch), env=env,
                              capture_output=True, text=True, timeout=120)


class Wrapper(unittest.TestCase):
    # 5 #56: a batch file, a shell and 8191 characters are each refused before a
    # spawn, and there is no shell form to make the first two work. No docstring
    # on the first test: core/seed_runner.py reads the verdict from the method
    # line, and unittest prints a docstring in its place.
    def test_a_batch_file_and_a_shell_are_refused_as_the_target(self):
        for target in ("run.cmd", "run.bat", "run.cmd ", "run.bat.",
                       r"scripts\run.cmd", "cmd.exe", "CMD.EXE", "powershell.exe",
                       "pwsh", "cmd "):
            with self.subTest(target=target):
                with self.assertRaises(brief.BriefRefused) as caught:
                    brief.argv(target, ["--suite", "core/tests"])
                self.assertIn(caught.exception.code,
                              ("cmd_target_refused", "shell_target_refused"))
                self.assertIn("python", caught.exception.detail)
        # There is no shell form: the surface is gone, not merely unused.
        with self.assertRaises(TypeError):
            brief.argv("run.cmd", [], shell_form=True)
        # A normal program is passed through, arguments and all.
        self.assertEqual(brief.argv("python.exe", ["-m", "x"]),
                         ["python.exe", "-m", "x"])

        done = cli("argv", "--target", "run.cmd")
        self.assertEqual(done.returncode, brief.EXIT_REFUSED, done.stdout)
        self.assertIn("cmd_target_refused", done.stdout)
        done = cli("argv", "--target", "report.py", "--arg=--suite")
        self.assertEqual(done.returncode, brief.EXIT_OK, done.stdout)
        self.assertEqual(done.stdout.strip(), "report.py --suite")

    def test_bom_and_the_8191_character_window(self):
        with tempfile.TemporaryDirectory(prefix="brief-wrap-") as tmp:
            written = brief.write(TEXT, tmp, session_id="relay-one",
                                  output_file="report.json",
                                  limits={"timeout_s": 600})
            raw = written.path.read_bytes()
            self.assertFalse(raw.startswith(brief.BOM), "the brief carries a BOM")
            self.assertNotIn(b"\r\n", raw, "the brief was written with CRLF")
            plain, bom, _crlf = shapes(tmp)
            from_bom = brief.read(bom)
            from_plain = brief.read(plain)
            self.assertEqual(from_bom["body"], from_plain["body"])
            # A-3: a kept file is hashed by its exact bytes, so a BOM is a
            # different file's digest (the folding is the tracked sources' rule)
            self.assertNotEqual(from_bom["digest"], from_plain["digest"])

            self.assertEqual(len(brief.argv("python.exe", ["a" * 8190])[1]), 8190)
            long_text = "b" * 8191
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.argv("python.exe", [long_text])
            self.assertEqual(caught.exception.code, "argv_too_long")
            self.assertNotIn(long_text[:64], str(caught.exception))
            self.assertIn("8191", str(caught.exception))
            with self.assertRaises(brief.BriefRefused):
                brief.argv("python.exe", ["c" * 8192])


class Digest(unittest.TestCase):
    def test_a_long_brief_arrives_whole_with_digest_output_and_limits(self):
        body = "\n".join(f"step {n}: do the thing and record it"
                         for n in range(1, 201))
        with tempfile.TemporaryDirectory(prefix="brief-long-") as tmp:
            written = brief.write(body, tmp, session_id="session_A7",
                                  output_file="report.json",
                                  limits={"timeout_s": 600,
                                          "max_output_bytes": 4096})
            read_back = brief.read(written.path)
            self.assertEqual(read_back["session_id"], "session_A7")
            self.assertEqual(read_back["output"], "report.json")
            self.assertEqual(read_back["limits"],
                             {"timeout_s": "600", "max_output_bytes": "4096"})
            self.assertEqual(read_back["body"].rstrip("\n"), body)
            self.assertEqual(read_back["relay_id"], written.relay_id)
            # The digest is of the file the worker reads, through the frozen rule.
            self.assertEqual(written.digest,
                             hashlib.sha256(written.path.read_bytes()).hexdigest())
            self.assertEqual(brief.verify(written.path, written.digest),
                             written.digest)

    def test_crlf_and_lf_are_two_digests_of_a_kept_file(self):
        """A-3: the kept brief is hashed by its exact bytes (R24), not folded."""
        with tempfile.TemporaryDirectory(prefix="brief-eol-") as tmp:
            plain, bom, crlf = shapes(tmp)
            plain_digest = brief.digest_of(plain)
            self.assertNotEqual(crlf.read_bytes(), plain.read_bytes())
            self.assertNotEqual(plain_digest, brief.digest_of(crlf),
                                "CRLF was folded away")
            self.assertNotEqual(plain_digest, brief.digest_of(bom),
                                "a BOM was folded away")
            self.assertEqual(plain_digest,
                             hashlib.sha256(plain.read_bytes()).hexdigest())
            with self.assertRaises(brief.BriefRefused):
                brief.verify(crlf, plain_digest)

    def test_one_changed_byte_is_found(self):
        with tempfile.TemporaryDirectory(prefix="brief-byte-") as tmp:
            written = brief.write(TEXT, tmp, session_id="relay-one",
                                  output_file="report.json",
                                  limits={"timeout_s": 60})
            self.assertTrue(brief.matches(written.path, written.digest))
            raw = bytearray(written.path.read_bytes())
            raw[raw.index(b"line 001")] = ord("L")
            written.path.write_bytes(bytes(raw))
            self.assertFalse(brief.matches(written.path, written.digest))
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.verify(written.path, written.digest)
            self.assertEqual(caught.exception.code, "brief_digest_mismatch")
            self.assertEqual(brief.read(written.path)["session_id"], "relay-one")

    def test_a_brief_that_is_not_utf8_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="brief-utf8-") as tmp:
            path = Path(tmp) / "bad.md"
            path.write_bytes(b"# brief x\n\xff\xfe\nbody\n")
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.read(path)
            self.assertEqual(caught.exception.code, "brief_unreadable")
            # A-3: the digest is of the bytes; the text reader is what refuses
            self.assertEqual(brief.digest_of(path),
                             hashlib.sha256(path.read_bytes()).hexdigest())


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
            again = brief.write("the same body\n", tmp, session_id="session_1",
                                output_file="report.json",
                                limits={"timeout_s": 60}, name="lane-beta")
            self.assertEqual(again.path, first.path)
            self.assertEqual(again.digest, first.digest)
            # One relay, two display names: two briefs, never an overwritten one.
            renamed = brief.write("the same body\n", tmp, session_id="session_1",
                                  output_file="report.json",
                                  limits={"timeout_s": 60}, name="lane-gamma")
            self.assertNotEqual(renamed.path, first.path)
            self.assertTrue(brief.matches(first.path, first.digest))


class Parts(unittest.TestCase):
    # AUT-2: a brief that does not say where its output goes or what bounds it is
    # not a brief, and what it says must read back the same. No docstring on the
    # first test: see Wrapper above.
    def test_a_brief_without_its_parts_is_refused(self):
        self.assertEqual(brief.delivery("file"), "file")
        self.assertEqual(brief.delivery("stdin"), "stdin")
        with self.assertRaises(brief.BriefRefused) as caught:
            brief.delivery("argument")
        self.assertEqual(caught.exception.code, "brief_delivery_refused")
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

    def test_a_limit_reads_back_as_it_was_given(self):
        with tempfile.TemporaryDirectory(prefix="brief-limits-") as tmp:
            written = brief.write("body\n", tmp, session_id="s",
                                  output_file="r.json",
                                  limits={"suite": "core tests",
                                          "timeout_s": "60"})
            self.assertEqual(brief.read(written.path)["limits"],
                             {"suite": "core tests", "timeout_s": "60"})
            for bad in ({"suite": 'a"b'}, {"suite": "a\nb"}, {"na me": "x"},
                        {"timeout_s": "   "}):
                with self.subTest(limits=bad):
                    with self.assertRaises(brief.BriefRefused) as caught:
                        brief.write("body\n", tmp, session_id="s",
                                    output_file="r.json", limits=bad)
                    self.assertEqual(caught.exception.code, "brief_incomplete")

    def test_a_header_that_cannot_be_written_is_refused_not_written_cut(self):
        with tempfile.TemporaryDirectory(prefix="brief-header-") as tmp:
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.write("body\n", tmp, session_id="s\noutput: other",
                            output_file="r.json", limits={"t": "1"})
            self.assertEqual(caught.exception.code, "brief_incomplete")
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.write("body\n", tmp, session_id="s", output_file="r\nx",
                            limits={"t": "1"})
            self.assertEqual(caught.exception.code, "brief_incomplete")
            with self.assertRaises(brief.BriefRefused) as caught:
                brief.write("a lone \ud800 surrogate\n", tmp, session_id="s",
                            output_file="r.json", limits={"t": "1"})
            self.assertEqual(caught.exception.code, "brief_unencodable")


class Production(unittest.TestCase):
    def test_the_shipped_cli_writes_through_relative_paths(self):
        """The entry point as it ships: relative paths, default clock, no stand-in."""
        with tempfile.TemporaryDirectory(prefix="brief-prod-") as tmp:
            folder = Path(tmp)
            (folder / "text.md").write_text("read me\nand write report.json\n",
                                            encoding="utf-8")
            done = cli("write", "--text-file", "text.md", "--folder", "out",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60", "--json", cwd=folder)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            import json as json_module
            report = json_module.loads(done.stdout)
            path = Path(report["path"])
            self.assertTrue(path.is_file(), path)
            self.assertTrue(same_path(path.parent, folder / "out"),
                            "the brief is not in the folder it was asked for")
            self.assertTrue(brief.matches(path, report["digest"]))
            self.assertEqual(brief.read(path)["limits"], {"timeout_s": "60"})
            # A text file that is not UTF-8 is a typed refusal, not a traceback.
            (folder / "bad.md").write_bytes(b"\xff\xfe")
            done = cli("write", "--text-file", "bad.md", "--folder", "out",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "t=1", cwd=folder)
            self.assertEqual(done.returncode, brief.EXIT_REFUSED)
            self.assertIn("brief_unreadable", done.stdout)
            self.assertNotIn("Traceback", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
