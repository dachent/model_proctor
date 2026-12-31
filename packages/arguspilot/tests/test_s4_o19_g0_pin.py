#!/usr/bin/env python3
"""S4-O19 (F-2) C-1..C-4: the G0 pin read from the code host, in one unit.

Every node runs the shipped path: the operator command's own `main`, the real
`Governor.tick()` over the kit's temporary root, or the shipped hosts over the
recorded platform.

  * `HostRead` -- the first commit on a ref that holds the manifest is read from
    the host, oldest first, and a ref that holds no such commit is a stated
    absence (C-1);
  * `Command` -- `scripts/pin_g0.py` pins that commit from the host through the
    governor's own adapter, refuses a `--sha` that is not it, reads no local
    checkout (no `--root`, no `GIT_DIR`), records the pushing account when the
    host states one and says when it does not, and holds while the init lock is
    held (C-1, C-4);
  * `Crash` -- a crash between the pin and its rulings leaves no pin, the next
    tick holds, a second pin completes once (C-2);
  * `OtherRepo` -- a pin of another repository is named in the tick's own facts
    and does not refuse the start (C-3).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_o19_*.py" -v
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(PKG))

import gov_kit  # noqa: E402
import adapter_doubles  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import platform_double  # noqa: E402
import state_schema  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import g0_pin  # noqa: E402
import pin_g0  # noqa: E402

REPO = platform_double.REPO
BASE = adapter_doubles.BASE_SHA
BASE_REF = adapter_doubles.BASE_REF
MANIFEST = "docs/g0/manifest.json"
G0 = adapter_doubles.sha_of("the G0 commit that holds the manifest")
LATER = adapter_doubles.sha_of("a later commit that moved S2")
ORPHAN = adapter_doubles.sha_of("a forged commit no ref holds")


def manifest_blobs():
    """This checkout's own G0 receipt: the manifest and every scope text."""
    raw = (REPO_ROOT / MANIFEST).read_bytes()
    rows = json.loads(raw.decode("utf-8"))
    blobs = {MANIFEST: raw}
    for entry in rows["scopes"]:
        blobs[entry["file"]] = (REPO_ROOT / entry["file"]).read_bytes()
    return blobs


def g0_platform():
    """One main: the base without the manifest, G0 with it, then a moved S2."""
    state = platform_double.platform()
    blobs = manifest_blobs()
    trees = {"tree-g0": {}, "tree-later": {}}
    store = {}
    for index, path in enumerate(sorted(blobs)):
        name = "blob-g0-%02d" % index
        store[name] = blobs[path]
        trees["tree-g0"][path] = name
        trees["tree-later"][path] = name
    moved = "blob-g0-moved"
    store[moved] = blobs["docs/g0/scopes/S2.md"] + b"\n# moved after the approval\n"
    trees["tree-later"]["docs/g0/scopes/S2.md"] = moved
    state.commits[G0] = {"tree": "tree-g0", "message": "the owner's G0 push",
                         "parents": [BASE]}
    state.commits[LATER] = {"tree": "tree-later", "message": "a later commit",
                            "parents": [G0]}
    # a commit that holds the manifest and that no ref reaches
    state.commits[ORPHAN] = {"tree": "tree-orphan", "message": "forged",
                             "parents": []}
    state.trees["tree-orphan"] = dict(trees["tree-g0"])
    state.trees.update(trees)
    state.blobs.update(store)
    state.branches["main"] = LATER
    return state


class Reply:
    """The pinned revision's blobs, and a read that fails where a test says."""

    def __init__(self, blobs, crash_manifest_read=None):
        self.blobs = dict(blobs)
        self.crash_manifest_read = crash_manifest_read
        self.manifest_reads = 0

    def read_blob(self, rev, path):
        if path not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.KEY_LOOKUP_MISSING, path)
        if path == MANIFEST:
            self.manifest_reads += 1
            if self.manifest_reads == self.crash_manifest_read:
                raise RuntimeError("the process died before the rulings were read")
        return self.blobs[path]


class HostRead(unittest.TestCase):
    """C-1: the first commit holding the path, from the platform's own answer."""

    def test_github_states_the_first_commit_holding_the_manifest(self):
        import hosts
        state = g0_platform()
        host = hosts.GitHubHost(platform_double.github(state), REPO)
        first = host.first_commit_with_path("main", MANIFEST)
        self.assertEqual(first.sha, G0)
        self.assertIsNone(first.pusher)

    def test_bitbucket_states_the_same_first_commit(self):
        import hosts
        state = g0_platform()
        host = hosts.BitbucketHost(platform_double.bitbucket(state), REPO,
                                   principal="gov-bot")
        self.assertEqual(host.first_commit_with_path("main", MANIFEST).sha, G0)

    def test_a_ref_holding_no_such_path_is_a_stated_absence(self):
        import hosts
        state = g0_platform()
        host = hosts.GitHubHost(platform_double.github(state), REPO)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.first_commit_with_path("main", "docs/g0/no-such-file.json")
        self.assertTrue(caught.exception.not_found)


class Command(unittest.TestCase):
    """C-1/C-4: the operator command reads the host, never a checkout."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s4-o19-pin-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        conn = state_schema.open_control(self.state / "control.db", create=True)
        conn.close()
        self.platform = self.tmp / "platform.json"
        platform_double.save(g0_platform(), self.platform)
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps(
            {"adapters": "fake", "fake_code_host": str(self.platform)}),
            encoding="utf-8")
        self.forged = self.tmp / "forged"
        self.forged.mkdir()

    def run_pin(self, *extra):
        argv = ["--state", str(self.state), "--config", str(self.config),
                "--repo", REPO, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pin_g0.main(argv)
        text = out.getvalue().strip()
        return code, json.loads(text) if text else {}

    def rows(self):
        conn = state_schema.open_control(self.state / "control.db",
                                         create=False)
        try:
            pin = conn.execute("SELECT repo, ref, sha, pusher, pusher_recorded "
                               "FROM g0_manifest ORDER BY rowid").fetchall()
            rulings = conn.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
            return [tuple(one) for one in pin], rulings
        finally:
            conn.close()

    def test_the_command_pins_the_first_commit_on_main_from_the_host(self):
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertTrue(record["ok"], record)
        self.assertEqual(record["pin"]["sha"], G0, record)
        self.assertEqual(record["pin"]["repo"], REPO)
        self.assertEqual(record["pin"]["ref"], "main")
        self.assertEqual(record["rulings"], 9, record)
        self.assertIsNone(record["pin"]["pusher"])
        self.assertEqual(record["pin"]["pusher_recorded"], 0)
        rows, rulings = self.rows()
        self.assertEqual(rows, [(REPO, "main", G0, None, 0)], rows)
        self.assertEqual(rulings, 9)

    def test_a_sha_that_is_not_that_commit_is_refused(self):
        code, record = self.run_pin("--sha", LATER)
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.STALE_REVISION, record)
        self.assertIn(G0, record.get("detail") or "")
        self.assertEqual(self.rows()[0], [])

    def test_a_forged_commit_no_ref_holds_is_refused(self):
        code, record = self.run_pin("--sha", ORPHAN)
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.STALE_REVISION, record)
        self.assertEqual(self.rows()[0], [])

    def test_no_local_checkout_and_no_git_dir_is_read(self):
        saved = os.environ.get("GIT_DIR")
        os.environ["GIT_DIR"] = str(self.forged)
        try:
            code, record = self.run_pin("--sha", ORPHAN)
        finally:
            if saved is None:
                os.environ.pop("GIT_DIR", None)
            else:
                os.environ["GIT_DIR"] = saved
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.STALE_REVISION, record)
        self.assertEqual(self.rows()[0], [])

    def test_root_is_not_an_option(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_pin("--root", str(self.forged))
        self.assertEqual(caught.exception.code, 2)

    def test_a_stated_pushing_account_is_recorded(self):
        real = platform_double.github_in_file

        def with_pusher(path):
            inner = real(path)

            def call(method, url, headers, payload):
                answer = inner(method, url, headers, payload)
                if method == "GET" and "/commits?" in url:
                    body = json.loads(answer.body or b"[]")
                    for row in body:
                        if isinstance(row, dict):
                            row["pusher"] = {"login": "acct-owner"}
                    answer.body = json.dumps(body).encode("utf-8")
                return answer
            return call

        with mock.patch.object(platform_double, "github_in_file", with_pusher):
            code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["pusher"], "acct-owner", record)
        self.assertEqual(record["pin"]["pusher_recorded"], 1)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0, "acct-owner", 1)])

    def test_a_held_init_lock_refuses_the_pin(self):
        import state_service
        with state_service.init_lock(self.state, "a governor"):
            code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.LOCK_HELD, record)
        self.assertEqual(self.rows()[0], [])


class Crash(GovCase):
    """C-2: a pin is its rulings too; a crash leaves neither."""

    def setUp(self):
        super().setUp()
        self.blobs = manifest_blobs()
        self._gov = None

    def build(self):
        if self._gov is None:
            self._gov = GovCase.governor(self)
            for path, text in self.blobs.items():
                self._gov._raw_code_host.blobs[(BASE, path)] = text
        return self._gov

    def refused(self, report):
        return [one for one in report.dispatch["refused"]
                if one.get("target") == "t-1"]

    def count(self, table):
        return self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]

    def test_a_crash_between_the_pin_and_its_rulings_is_no_pin(self):
        host = Reply(self.blobs, crash_manifest_read=2)
        ledger = ledger_module.Ledger(conn=self.conn)
        register = grant_register.AuthorityRegister(ledger)
        with self.assertRaises(g0_pin.PinRefused):
            g0_pin.pin(ledger, register, host, gov_kit.TARGET["repo"],
                       BASE_REF, BASE)
        self.assertEqual(self.count("g0_manifest"), 0)
        self.assertEqual(self.count("rulings"), 0)
        report = self.tick(self.build())
        rows = self.refused(report)
        self.assertEqual(len(rows), 1, report.dispatch)
        self.assertEqual(rows[0]["code"], "scope_ruling_missing", rows[0])
        self.assertEqual(report.dispatch["started"], [])
        # the pin names the target's own repository: M-3 holds a target that
        # holds a manifest with no pin for itself, whatever pin is stored
        record = g0_pin.pin(ledger, register, Reply(self.blobs),
                            gov_kit.TARGET["repo"], BASE_REF, BASE)
        self.assertEqual(record["rulings"], 9, record)
        report = self.tick(self.build())
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(self.count("g0_manifest"), 1)
        self.assertEqual(self.count("rulings"), 9)
        imports = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='manifest' AND "
            "kind='import'").fetchone()[0]
        self.assertEqual(imports, 1)


class OtherRepo(GovCase):
    """C-3: a pin of another repository is named, and does not refuse the start."""

    def setUp(self):
        super().setUp()
        self.blobs = manifest_blobs()
        self._gov = None

    def build(self):
        if self._gov is None:
            self._gov = GovCase.governor(self)
            for path, text in self.blobs.items():
                # the target holds no manifest of its own (M-3: one that did
                # would be held, not started); its scope texts are its own
                if path == MANIFEST:
                    continue
                self._gov._raw_code_host.blobs[(BASE, path)] = text
        return self._gov

    def test_a_pin_of_another_repository_is_named_and_does_not_refuse(self):
        ledger = ledger_module.Ledger(conn=self.conn)
        register = grant_register.AuthorityRegister(ledger)
        ledger.import_manifest(ledger.connection(), Reply(self.blobs),
                               "someone/else", BASE_REF, BASE,
                               pusher="the-owner")
        report = self.tick(self.build())
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.dispatch["refused"], [], report.dispatch)
        named = [one for one in report.named
                 if isinstance(one, dict)
                 and one.get("code") == "g0_other_repository"]
        self.assertTrue(named, report.named)
        self.assertIn("someone/else", json.dumps(named[0]))
        self.assertIn(gov_kit.TARGET["repo"], json.dumps(named[0]))


if __name__ == "__main__":
    unittest.main()
