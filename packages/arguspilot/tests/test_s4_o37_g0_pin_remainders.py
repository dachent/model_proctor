#!/usr/bin/env python3
"""S4-O37 (F-22): the G0 pin's remainders, AA-1..AA-4, at the shipped paths.

  * `A1ProtectedBase` -- the unpinned question is asked of the protected base
    `main` as well as the target's base (`scope_gate._unpinned`);
  * `A2RefAbsence` -- a ref the host does not hold is held, not free
    (`g0_pin.unpinned`, over the shipped hosts and through the tick);
  * `A3ProjectBlock` -- the project block is read where the adapters read it,
    by the same function (`scripts/pin_g0.py`'s `main`);
  * `A4NewestImport` -- a pin's newest import event is the one both readers
    read (`core/grant_register.py::_pin_row`, over the shipped command).

Every node runs the shipped operator command, the real `Governor.tick()` over
the kit's temporary root, or the shipped `GitHubHost`/`BitbucketHost` over the
recorded platform (the function the tick calls, for the states the tick cannot
make reachable).

Run: python -m unittest test_s4_o37_g0_pin_remainders -v
"""
import contextlib
import copy
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(PKG))

import gov_kit  # noqa: E402
import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import platform_double  # noqa: E402
import state_schema  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import g0_pin  # noqa: E402
import pin_g0  # noqa: E402

REPO = platform_double.REPO
BASE_REF = adapter_doubles.BASE_REF
BASE_SHA = adapter_doubles.BASE_SHA
MANIFEST = "docs/g0/manifest.json"
G0 = adapter_doubles.sha_of("the G0 commit that holds the manifest")


def manifest_parts():
    """This checkout's own G0 receipt: the parsed manifest and every file."""
    raw = (REPO_ROOT / MANIFEST).read_bytes()
    rows = json.loads(raw.decode("utf-8"))
    blobs = {MANIFEST: raw}
    for entry in rows["scopes"]:
        blobs[entry["file"]] = (REPO_ROOT / entry["file"]).read_bytes()
    return rows, blobs


def g0_platform():
    """One `main`: the base, then the G0 commit that holds the manifest."""
    _rows, blobs = manifest_parts()
    state = platform_double.platform()
    state.trees["tree-g0"] = {}
    for index, path in enumerate(sorted(blobs)):
        name = "blob-g0-%02d" % index
        state.blobs[name] = blobs[path]
        state.trees["tree-g0"][path] = name
    state.commits[G0] = {"tree": "tree-g0", "message": "the owner's G0 push",
                         "parents": [BASE_SHA]}
    state.branches["main"] = G0
    return state


class TickCase(GovCase):
    """The real `Governor.tick()` whose code host is the recorded platform."""

    def setUp(self):
        super().setUp()
        self._gov = None
        _repo, self.checkout_sha = self.roots.checkout()
        self.state_doc = platform_double.platform()

    def platform_file(self, state):
        path = Path(self.roots.tmp) / "platform.json"
        platform_double.save(state, path)
        return str(path)

    def seed_tree(self, name, blobs):
        state = self.state_doc
        tree = {}
        for index, path in enumerate(sorted(blobs)):
            blob = "blob-%s-%02d" % (name, index)
            state.blobs[blob] = blobs[path]
            tree[path] = blob
        state.trees["tree-" + name] = tree
        return "tree-" + name

    def seed_base(self, blobs, *, name="base", parents=()):
        """The base ref's own commit: the clone's HEAD, with this tree."""
        self.state_doc.commits[self.checkout_sha] = {
            "tree": self.seed_tree(name, blobs), "message": "the base",
            "parents": list(parents)}
        self.state_doc.branches[BASE_REF] = self.checkout_sha
        return self.checkout_sha

    def seed_g0_on_main(self):
        """`main` holds the owner's G0 commit, a child of the target's base."""
        _rows, blobs = manifest_parts()
        self.state_doc.commits[G0] = {
            "tree": self.seed_tree("g0", blobs),
            "message": "the owner's G0 push",
            "parents": [self.checkout_sha]}
        self.state_doc.branches["main"] = G0
        return blobs

    def build(self, targets=None):
        if self._gov is None:
            over = {"fake_code_host": self.platform_file(self.state_doc)}
            if targets is not None:
                over["targets"] = targets
            self._gov = GovCase.governor(self, **over)
        return self._gov

    def run_tick(self, governor=None):
        return GovCase.tick(self, governor or self.build())

    def refused(self, report, target="t-1"):
        return [one for one in report.dispatch["refused"]
                if one.get("target") == target]

    def started(self, report):
        return [one["target"] for one in report.dispatch["started"]]


class A1ProtectedBase(TickCase):
    """AA-1: the protected base `main` is asked, not only the target's base.

    R24 (`design/HARNESS_V3_PLAN.md:162`): "S2 takes the first commit on `main`
    that holds the manifest". A sprint integration branch cut before G0, or a
    store restored to before the pin, must not free a project whose `main`
    holds the owner's manifest.
    """

    def test_the_protected_bases_manifest_holds_a_base_cut_before_it(self):
        self.seed_g0_on_main()
        self.seed_base({})
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "scope_ruling_missing", refused[0])
        self.assertEqual(refused[0]["subject"], "manifest", refused[0])
        self.assertIn("main", refused[0]["detail"], refused[0])
        again = self.run_tick(self.build())
        self.assertEqual(self.started(again), [], again.dispatch)
        self.assertEqual(len(self.refused(again)), 1, again.dispatch)

    def test_another_repositorys_pin_does_not_free_the_protected_bases_manifest(self):
        self.seed_g0_on_main()
        self.seed_base({})
        import hosts
        host = hosts.GitHubHost(platform_double.github(self.state_doc), REPO)
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.import_manifest(self.conn, host, "someone/else", "main", G0)
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "scope_ruling_missing", refused[0])
        self.assertEqual(refused[0]["subject"], "manifest", refused[0])


class A2Tick(TickCase):
    """AA-2: a protected base the host does not hold is held, not free."""

    def test_a_protected_base_the_host_does_not_hold_holds_the_lane(self):
        self.seed_base({})
        del self.state_doc.branches["main"]
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "scope_ruling_missing", refused[0])
        self.assertEqual(refused[0]["subject"], "manifest", refused[0])
        self.assertIn("main", refused[0]["detail"], refused[0])


class A2RefAbsence(unittest.TestCase):
    """AA-2: a ref the host does not hold is held, on both shipped hosts.

    `g0_pin.unpinned` treated every 404 of the path's history as "the branch
    holds no manifest", so a misspelled or removed base ref (`origin/main`,
    `no-such-branch`) answered `free`. The branch's absence is a different
    answer: the base cannot be read, so the store is held.
    """

    def setUp(self):
        import hosts
        self.hosts = hosts
        self.state = platform_double.platform()
        self.github = hosts.GitHubHost(platform_double.github(self.state), REPO)
        self.bitbucket = hosts.BitbucketHost(
            platform_double.bitbucket(self.state), REPO, principal="gov-bot")

    def test_a_ref_the_host_does_not_hold_is_held_on_github(self):
        for ref in ("origin/main", "no-such-branch"):
            verdict, why = g0_pin.unpinned(self.github, ref)
            self.assertEqual(verdict, "held", (ref, why))
            self.assertIn(ref, why)

    def test_a_ref_the_host_does_not_hold_is_held_on_bitbucket(self):
        for ref in ("origin/main", "no-such-branch"):
            verdict, why = g0_pin.unpinned(self.bitbucket, ref)
            self.assertEqual(verdict, "held", (ref, why))
            self.assertIn(ref, why)

    def test_a_real_404_is_held(self):
        def not_there(method, url, headers, payload):
            return self.hosts.Reply(404, b'{"message": "Not Found"}')
        host = self.hosts.GitHubHost(not_there, REPO)
        verdict, why = g0_pin.unpinned(host, "origin/integration/s1")
        self.assertEqual(verdict, "held", why)
        self.assertIn("origin/integration/s1", why)

    def test_an_existing_ref_without_the_manifest_is_still_free(self):
        for host in (self.github, self.bitbucket):
            verdict, why = g0_pin.unpinned(host, BASE_REF)
            self.assertEqual(verdict, "free", why)


class CommandBase(unittest.TestCase):
    """One state folder, one recorded G0 platform, the shipped command's `main`."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s4-o37-pin-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        conn = state_schema.open_control(self.state / "control.db", create=True)
        conn.close()
        self.platform = self.tmp / "platform.json"
        self.state_doc = g0_platform()
        platform_double.save(self.state_doc, self.platform)
        self.config_path = self.tmp / "config.json"

    def write_config(self, body):
        self.config_path.write_text(json.dumps(body), encoding="utf-8")

    def run_pin(self, *extra, config=None):
        argv = ["--state", str(self.state),
                "--config", str(config or self.config_path),
                "--repo", REPO, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pin_g0.main(argv)
        text = out.getvalue().strip()
        return code, json.loads(text) if text else {}

    def rows(self):
        conn = state_schema.open_control(self.state / "control.db", create=False)
        try:
            pin = conn.execute("SELECT repo, ref, sha FROM g0_manifest "
                               "ORDER BY rowid").fetchall()
            rulings = conn.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
            imports = conn.execute(
                "SELECT COUNT(*) FROM events WHERE entity_type='manifest' AND "
                "kind='import'").fetchone()[0]
            return [tuple(one) for one in pin], rulings, imports
        finally:
            conn.close()


#: The recorded platform a kimi-code config's transport factory answers from.
TRANSPORT_STATE = {}


def code_transport():
    """The factory a kimi-code config names: the recorded platform's GitHub."""
    return platform_double.github(TRANSPORT_STATE["state"])


def code_credential():
    """The factory a kimi-code config names: an invented bearer, never a value."""
    return lambda: "an-invented-bearer"


class A3ProjectBlock(CommandBase):
    """AA-3: the project block is read where the adapters read it.

    The adapters read `project` from the family's block (`config["adapters"]`)
    with the top-level key as the fallback. The pin command read only the
    top-level key, so a `default_branch` stated in the block was silently
    ignored and the pin was taken from `main` anyway.
    """

    def kimi_config(self, project):
        sha = hashlib.sha256(
            json.dumps(project, sort_keys=True).encode("utf-8")).hexdigest()
        return {"adapters": {"family": "kimi-code", "project": project,
                             "project_sha256": sha,
                             "code_transport": __name__ + ":code_transport",
                             "code_credential": __name__ + ":code_credential"}}

    def project(self, branch):
        import kimi_fixtures
        body = copy.deepcopy(kimi_fixtures.PROJECT)
        body["code"]["repo"] = REPO
        body["code"]["default_branch"] = branch
        return body

    def test_the_block_project_names_the_base_the_command_reads(self):
        self.write_config(self.kimi_config(self.project("feature/forged")))
        TRANSPORT_STATE["state"] = self.state_doc
        code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), "ref_unknown", record)
        self.assertEqual(self.rows()[0], [])

    def test_a_valid_block_project_still_pins_the_protected_base(self):
        self.write_config(self.kimi_config(self.project("main")))
        TRANSPORT_STATE["state"] = self.state_doc
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["sha"], G0, record)
        self.assertEqual(record["pin"]["ref"], "main", record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])


class A4NewestImport(CommandBase):
    """AA-4: the pin's newest import event is the one both readers read.

    A pin imported before the event carried `ruling_hashes` and `files` is
    filled in by a second import event when the same commit is pinned again.
    `ledger.manifest_files` already read the newest event; `_pin_row` read the
    oldest, so the register refused a pin the ledger could read and the fill-in
    could never complete.
    """

    def setUp(self):
        super().setUp()
        self.write_config({"adapters": "fake",
                           "fake_code_host": str(self.platform)})

    def legacy_pin(self):
        """One pin as an earlier writer left it: scopes only, no paths, no rulings."""
        rows, blobs = manifest_parts()
        scopes = {entry["id"]: ledger_module.text_hash(blobs[entry["file"]])
                  for entry in rows["scopes"]}
        rulings = len(rows["rulings"]) + len(rows.get("defaults") or {})
        at = "2026-12-20T08:00:00"
        conn = state_schema.open_control(self.state / "control.db", create=False)
        try:
            manifest_id = "g0-" + G0
            conn.execute(
                "INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                "scope_count, ruling_count, imported_at) VALUES(?,?,?,?,?,?,?,?)",
                (manifest_id, REPO, "main", G0, "the-owner", len(scopes),
                 rulings, at))
            ledger_module.Ledger(conn=conn).append(conn, ifc.Event(
                event_id="manifest:%s:import:1" % manifest_id, kind="import",
                entity_type="manifest", entity_id=manifest_id, at=at,
                payload={"repo": REPO, "ref": "main", "sha": G0,
                         "scopes": scopes, "scope_count": len(scopes),
                         "ruling_count": rulings}), 0)
            conn.commit()
        finally:
            conn.close()

    def readers(self):
        """(the ledger's files, the register's files and ruling ids)."""
        import grant_register
        conn = state_schema.open_control(self.state / "control.db", create=False)
        try:
            ledger = ledger_module.Ledger(conn=conn)
            pin = grant_register.AuthorityRegister(ledger).pin()
            return (ledger.manifest_files(conn), pin["files"],
                    sorted(pin["ruling_hashes"]))
        finally:
            conn.close()

    def test_the_newest_import_event_is_the_one_both_readers_read(self):
        self.legacy_pin()
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(record["rulings"], 9, record)
        self.assertEqual(self.rows(), ([(REPO, "main", G0)], 9, 2))
        files, from_pin, hashes = self.readers()
        self.assertEqual(len(files), 12, files)
        self.assertEqual(from_pin, files)
        self.assertEqual(len(hashes), 9, hashes)
        again, record = self.run_pin()
        self.assertEqual(again, 0, record)
        self.assertEqual(self.rows(), ([(REPO, "main", G0)], 9, 2))


if __name__ == "__main__":
    unittest.main()
