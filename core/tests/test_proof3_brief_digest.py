#!/usr/bin/env python3
"""RUN-2#2 and RUN-2#3 at their shipped commands.

RUN-2#2: "a brief of many lines arrives whole (digest read back) with its output
file and limits". The reader's objection was that returning the pre-write digest
instead of reading the file back stayed green. Two nodes answer it:

  * the shipped `brief.py write --json` writes a 400-line brief; the test reads
    the kept file itself, recomputes its sha256 and finds the whole body, the
    output file and both limits in the header;
  * `brief.write` is handed a reader that answers a digest the file does not
    hash to (`receipt_store.file_hash` is replaced for the call): the shipped
    function refuses `brief_digest_mismatch` — the digest it reports is the
    read-back's, never the bytes it held in memory.

RUN-2#3: "CRLF and LF checkouts give one hash". The shipped `interface_freeze.py
--write` freezes a tree by hashing its `PARTS` files through
`canonical_hash`; three fixture roots hold the same three files as LF, as CRLF,
and as LF with one byte changed. The first two must freeze to one `combined`
(and one hash per source file); the third must differ.

Run: python -m unittest discover -s core/tests -p "test_proof3_brief_digest.py" -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parent
REPO = CORE.parent
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import brief  # noqa: E402
import interface_freeze  # noqa: E402
import receipt_store  # noqa: E402

PY = sys.executable
BRIEF = PKG / "brief.py"
FREEZE = CORE / "interface_freeze.py"


def clean_env():
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class BriefWrite(unittest.TestCase):
    """RUN-2#2 through `brief.py write`, then the read-back rule."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-brief-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        # 400 lines, one counter (no clock): the brief is far past the 8191-
        # character command line Windows would cut it at
        self.body = "".join("step %d: do the thing and record it\n" % number
                            for number in range(1, 401))
        self.text = self.tmp / "brief.txt"
        self.text.write_bytes(self.body.encode("utf-8"))

    def write(self):
        done = subprocess.run(
            [PY, "-B", str(BRIEF), "write", "--text-file", str(self.text),
             "--folder", str(self.tmp / "out"), "--session-id", "sess-1",
             "--name", "lane-a", "--output", "report.json",
             "--limit", "timeout_s=600",
             "--limit", "max_output_bytes=4096", "--json"],
            capture_output=True, text=True, timeout=120, env=clean_env())
        body = json.loads(done.stdout)
        return done, body

    def test_a_long_brief_arrives_whole_with_its_output_file_and_limits(self):
        done, answer = self.write()
        self.assertEqual(done.returncode, 0, done.stdout[-800:])
        self.assertTrue(answer["ok"], answer)
        path = Path(answer["path"])
        self.assertTrue(path.is_file(), answer)
        raw = path.read_bytes()
        # the file is the brief: no BOM, LF only, its own sha256
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "the brief carries a BOM")
        self.assertNotIn(b"\r", raw, "the brief was written with CRLF")
        kept = raw.decode("utf-8")
        self.assertEqual(answer["digest"], hashlib.sha256(raw).hexdigest(),
                         "the digest is not the kept file's")
        head, _sep, body = kept.partition("\n\n")
        self.assertEqual(body, self.body, "the body did not arrive whole")
        lines = head.split("\n")
        self.assertIn("session: sess-1", lines)
        self.assertIn("name: lane-a", lines)
        self.assertIn("output: report.json", lines)
        self.assertIn("limits: max_output_bytes=4096 timeout_s=600", lines)
        self.assertEqual(answer["output"], "report.json", answer)
        self.assertEqual(answer["limits"],
                         {"max_output_bytes": "4096", "timeout_s": "600"},
                         answer)

    def test_the_digest_reported_is_the_one_read_back_from_the_file(self):
        # the reader the writer uses is replaced for this call: the file does
        # not hash to what was written. A writer that reports the in-memory
        # digest answers with a brief; the shipped one reads the file back and
        # refuses with both hashes named.
        wrong = "f" * 64
        real = receipt_store.file_hash
        receipt_store.file_hash = lambda _path: wrong
        self.addCleanup(setattr, receipt_store, "file_hash", real)
        with self.assertRaises(brief.BriefRefused) as caught:
            brief.write("a note\n", self.tmp / "out", session_id="sess-1",
                        output_file="report.json", limits={"timeout_s": "600"})
        self.assertEqual(caught.exception.code, "brief_digest_mismatch")
        self.assertIn(wrong[:12], caught.exception.detail)
        self.assertIn("read back", caught.exception.detail)


class FreezeCanonical(unittest.TestCase):
    """RUN-2#3: two checkouts of one tree, LF and CRLF, freeze to one hash."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-freeze-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.parts = {}
        for name in interface_freeze.PARTS:
            raw = (REPO / name).read_bytes()
            self.parts[name] = raw

    def tree(self, name, *, crlf=False, changed=False):
        root = self.tmp / name
        for relative, raw in self.parts.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            text = raw.decode("utf-8").replace("\r\n", "\n")
            if crlf:
                text = text.replace("\n", "\r\n")
            target.write_bytes(text.encode("utf-8"))
        if changed:
            target = root / interface_freeze.PARTS[0]
            target.write_bytes(target.read_bytes() + b" \n")
        return root

    def freeze(self, root):
        done = subprocess.run(
            [PY, "-B", str(FREEZE), "--root", str(root), "--freeze",
             str(root / "docs" / "baseline" / "interface-freeze.json"),
             "--write"],
            capture_output=True, text=True, timeout=120, env=clean_env())
        self.assertEqual(done.returncode, 0, done.stdout[-800:]
                         + done.stderr[-800:])
        return json.loads((root / "docs" / "baseline" /
                           "interface-freeze.json").read_text(encoding="utf-8"))

    def test_lf_and_crlf_checkouts_freeze_to_one_hash(self):
        lf = self.freeze(self.tree("lf"))
        crlf = self.freeze(self.tree("crlf", crlf=True))
        for name in interface_freeze.PARTS:
            key = "source:" + name
            self.assertEqual(lf["definitions"][key],
                             crlf["definitions"][key],
                             "%s hashes differently in a CRLF checkout" % name)
        self.assertEqual(lf["combined"], crlf["combined"],
                         "the two checkouts froze to different trees")

    def test_one_changed_byte_is_a_different_hash(self):
        lf = self.freeze(self.tree("lf-control"))
        changed = self.freeze(self.tree("changed", changed=True))
        key = "source:" + interface_freeze.PARTS[0]
        self.assertNotEqual(lf["definitions"][key],
                            changed["definitions"][key])


if __name__ == "__main__":
    unittest.main()
