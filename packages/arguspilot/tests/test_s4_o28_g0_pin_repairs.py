#!/usr/bin/env python3
"""S4-O28 (F-13): Part M's findings, M-1..M-9, at the shipped paths.

Every node runs the operator command (`scripts/pin_g0.py`'s own `main`) or the
real `Governor.tick()` over the kit's temporary root; the host-level nodes run
the shipped `GitHubHost`/`BitbucketHost` over the recorded platform.

  * `CommandBase` -- one store, one recorded G0 platform, the command's `main`;
  * `M1Ref`  -- the pin comes from the configured base (`main`), never `--ref`;
  * `M2History` -- the unpinned question is the base's history, once per head;
  * `M3OtherRepo` -- another repository's pin holds a target that holds its own;
  * `M4Files` -- the scope paths are the pinned manifest's own;
  * `M5Named` -- `g0_unpinned` survives in the tick's own facts;
  * `M6SecondPin` -- a second pin at another commit is refused, no second row;
  * `M7Restore` -- the command writes nothing into an unaccepted restored store;
  * `M8Hosts` -- Bitbucket's renamed history, `refs/heads/`, the adapter's repo;
  * `M9Small` -- the config's db, a repeat pin in another case, an upper-case sha.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_o28_*.py" -v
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
BASE = adapter_doubles.BASE_SHA
BASE_REF = adapter_doubles.BASE_REF
PLATFORM_BASE = platform_double.BASE_SHA
MANIFEST = "docs/g0/manifest.json"
G0 = adapter_doubles.sha_of("the G0 commit that holds the manifest")
LATER = adapter_doubles.sha_of("a later commit that moved the manifest")
REWRITTEN = adapter_doubles.sha_of("main rewritten with the same bytes")


def manifest_parts():
    """This checkout's own G0 receipt: the parsed manifest and every file."""
    raw = (REPO_ROOT / MANIFEST).read_bytes()
    rows = json.loads(raw.decode("utf-8"))
    blobs = {MANIFEST: raw}
    for entry in rows["scopes"]:
        blobs[entry["file"]] = (REPO_ROOT / entry["file"]).read_bytes()
    return rows, blobs


def g0_platform(blobs=None, tip=None):
    """One main: the base, the G0 commit that holds the manifest, then `tip`.

    `tip` is a commit after G0 whose tree is the base's own: no manifest in it,
    so only the history still states where the manifest was (`tip_paths` moves
    the manifest instead of dropping it when a test wants that shape).
    """
    rows, files = manifest_parts()
    blobs = dict(files if blobs is None else blobs)
    state = platform_double.platform()
    state.trees["tree-g0"] = {}
    for index, path in enumerate(sorted(blobs)):
        name = "blob-g0-%02d" % index
        state.blobs[name] = blobs[path]
        state.trees["tree-g0"][path] = name
    state.commits[G0] = {"tree": "tree-g0", "message": "the owner's G0 push",
                         "parents": [BASE]}
    state.branches["main"] = G0
    return state


def add_tip(state, sha, tree, parent, branch="main"):
    state.commits[sha] = {"tree": tree, "message": "a later commit",
                          "parents": [parent]}
    state.branches[branch] = sha
    return sha


class CommandBase(unittest.TestCase):
    """One state folder, one recorded platform, the shipped command's `main`."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s4-o28-pin-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        conn = state_schema.open_control(self.state / "control.db", create=True)
        conn.close()
        self.platform = self.tmp / "platform.json"
        self.state_doc = g0_platform()
        platform_double.save(self.state_doc, self.platform)
        self.config_path = self.tmp / "config.json"
        self.config = {"adapters": "fake",
                       "fake_code_host": str(self.platform)}
        self.write_config()

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def run_pin(self, *extra, config=None):
        argv = ["--state", str(self.state),
                "--config", str(config or self.config_path),
                "--repo", REPO, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pin_g0.main(argv)
        text = out.getvalue().strip()
        return code, json.loads(text) if text else {}

    def rows(self, db=None):
        conn = state_schema.open_control(
            Path(db) if db is not None else self.state / "control.db",
            create=False)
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


class M1Ref(CommandBase):
    """M-1: the pin comes from the configured base; `--ref` is not an option."""

    def test_the_ref_option_is_not_accepted(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_pin("--ref", "main")
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.rows()[0], [])

    def test_the_pin_needs_no_ref_and_pins_the_first_commit_on_main(self):
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["sha"], G0, record)
        self.assertEqual(record["pin"]["ref"], "main", record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])

    def test_another_base_in_the_configuration_is_refused_by_name(self):
        self.config["project"] = {"code": {"default_branch": "feature/forged"}}
        self.write_config()
        code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), "ref_unknown", record)
        self.assertEqual(self.rows()[0], [])

    def test_a_commit_id_as_the_configured_base_is_refused(self):
        self.config["project"] = {"code": {"default_branch": LATER}}
        self.write_config()
        code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), "ref_unknown", record)
        self.assertEqual(self.rows()[0], [])

    def test_a_full_spelling_of_main_is_still_main(self):
        self.config["project"] = {"code": {"default_branch": "refs/heads/main"}}
        self.write_config()
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["sha"], G0, record)
        self.assertEqual(record["pin"]["ref"], "main", record)


class TickCase(GovCase):
    """The real `Governor.tick()` whose code host is the recorded platform.

    The kit's own clone stands (a start cuts a worktree from it), and the
    recorded platform answers the base ref at that clone's HEAD: one commit in
    both worlds, so the folder and the host agree.
    """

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


class M2History(TickCase):
    """M-2: the unpinned question is the base's history, once per head."""

    def test_a_manifest_moved_off_the_tip_still_holds_the_lane(self):
        _, blobs = manifest_parts()
        self.state_doc.commits[G0] = {
            "tree": self.seed_tree("g0", blobs),
            "message": "the owner's G0 push", "parents": []}
        later = {}
        for path, text in blobs.items():
            newpath = "docs/g0/moved/manifest.json" if path == MANIFEST else path
            later[newpath] = (
                text + b"\n# moved after the approval\n"
                if path == "docs/g0/scopes/S2.md" else text)
        self.seed_base(later, name="later", parents=[G0])
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "scope_ruling_missing", refused[0])
        self.assertEqual(refused[0]["subject"], "manifest", refused[0])

    def test_the_history_is_asked_once_per_head(self):
        self.seed_base({})
        targets = [dict(gov_kit.TARGET),
                   dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b")]
        governor = self.build(targets=targets)
        questions = []
        inner = governor._raw_code_host.first_commit_with_path

        def asked(ref, path):
            questions.append((ref, path))
            return inner(ref, path)

        governor._raw_code_host.first_commit_with_path = asked
        report = self.run_tick(governor)
        self.assertEqual(self.started(report), ["t-1", "t-2"], report.dispatch)
        self.assertEqual(len(questions), 1, questions)
        self.assertEqual(questions[0], (BASE_REF, MANIFEST), questions)


class M3OtherRepo(TickCase):
    """M-3: another repository's pin does not free a target with its own manifest."""

    def pin_elsewhere(self):
        import hosts
        host = hosts.GitHubHost(platform_double.github(self.state_doc), REPO)
        ledger = ledger_module.Ledger(conn=self.conn)
        return ledger.import_manifest(self.conn, host, "someone/else",
                                      BASE_REF, self.checkout_sha)

    def test_a_target_with_its_own_manifest_is_held_despite_the_other_pin(self):
        _, blobs = manifest_parts()
        self.seed_base(blobs)
        self.pin_elsewhere()
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "scope_ruling_missing", refused[0])
        self.assertEqual(refused[0]["subject"], "manifest", refused[0])


def renamed_manifest():
    """The receipt with S2's text moved to a path of the owner's own."""
    rows, blobs = manifest_parts()
    renamed = {}
    for entry in rows["scopes"]:
        source = entry["file"]
        path = ("docs/g0/renamed/S2-alt.md" if entry["id"] == "S2" else source)
        renamed[path] = blobs[source]
    body = dict(rows)
    body["scopes"] = [dict(entry, file=("docs/g0/renamed/S2-alt.md"
                                        if entry["id"] == "S2" else entry["file"]))
                      for entry in rows["scopes"]]
    raw = (json.dumps(body, indent=2) + "\n").encode("utf-8")
    renamed[MANIFEST] = raw
    return body, renamed


class M4Files(TickCase):
    """M-4: the scope documents are read at the paths the pinned manifest names."""

    def test_a_scope_at_another_path_is_read_where_the_manifest_puts_it(self):
        _body, blobs = renamed_manifest()
        self.seed_base(blobs)
        import hosts
        host = hosts.GitHubHost(platform_double.github(self.state_doc), REPO)
        ledger = ledger_module.Ledger(conn=self.conn)
        import grant_register
        register = grant_register.AuthorityRegister(ledger)
        record = g0_pin.pin(ledger, register, host, gov_kit.TARGET["repo"],
                            BASE_REF, self.checkout_sha)
        self.assertEqual(record["rulings"], 9, record)
        report = self.run_tick()
        self.assertEqual(self.refused(report), [], report.dispatch)
        self.assertEqual(self.started(report), ["t-1"], report.dispatch)


class M5Named(TickCase):
    """M-5: the `g0_unpinned` fact survives in the tick's own report."""

    def test_the_free_answer_is_named_in_the_tick_report(self):
        self.seed_base({})
        report = self.run_tick()
        self.assertEqual(self.started(report), ["t-1"], report.dispatch)
        named = [one for one in report.named
                 if isinstance(one, dict)
                 and one.get("code") == "g0_unpinned"]
        self.assertTrue(named, report.named)
        self.assertEqual(named[0]["subject"], "manifest", named[0])


class M6SecondPin(CommandBase):
    """M-6: a second pin at another commit is refused, and makes no second row."""

    def test_a_rewritten_history_is_not_a_second_pin(self):
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])
        # the same bytes at another commit: main rewritten, not the push G0 was
        state = self.state_doc
        state.commits[REWRITTEN] = {"tree": "tree-g0",
                                    "message": "the same bytes again",
                                    "parents": []}
        state.branches["main"] = REWRITTEN
        platform_double.save(state, self.platform)
        code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.SCHEMA_REFUSED, record)
        self.assertIn(G0, record.get("detail") or "", record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])
        self.assertEqual(self.rows()[2], 1, "a second import event was written")


class M7Restore(CommandBase):
    """M-7: the command writes nothing into a store whose restore is unaccepted."""

    def test_an_unaccepted_restored_store_is_refused(self):
        import backup
        import ops
        import resume
        took = ops.backup_now(self.state)
        path = Path(took["backup"]["backup"]) if isinstance(
            took["backup"].get("backup"), str) else None
        if path is None:
            path = Path(took["backup"]["path"])
        ops.restore(self.state, backup=str(path), replace=True)
        conn = state_schema.open_control(self.state / "control.db", create=False)
        try:
            self.assertEqual(resume.restore_state(conn)["state"], "unaccepted")
        finally:
            conn.close()
        code, record = self.run_pin()
        self.assertEqual(code, 2, record)
        self.assertEqual(record.get("code"), ifc.POLICY_REFUSED, record)
        rows, rulings, imports = self.rows()
        self.assertEqual(rows, [])
        self.assertEqual(rulings, 0)
        self.assertEqual(imports, 0)


class RenamedBitbucket:
    """Bitbucket's path history follows a rename: the oldest row predates it."""

    def __init__(self, rows, blobs, branch="main"):
        self.rows = list(rows)
        self.blobs = dict(blobs)
        self.branch = branch

    def __call__(self, method, url, headers, payload):
        import hosts
        parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(url)
        path = parsed.path
        if "/refs/branches/" in path:
            name = path.split("/refs/branches/", 1)[1]
            if name == self.branch:
                return hosts.Reply(200, json.dumps(
                    {"target": {"hash": self.rows[0]}}).encode("utf-8"))
            return hosts.Reply(404, b"{}")
        if "/commits/" in path and "path=" in parsed.query:
            body = {"values": [{"hash": one, "message": "a commit"}
                               for one in self.rows]}
            return hosts.Reply(200, json.dumps(body).encode("utf-8"))
        if "/src/" in path:
            rest = path.split("/src/", 1)[1]
            sha, _, rel = rest.partition("/")
            body = self.blobs.get((sha, rel))
            if body is None:
                return hosts.Reply(404, b"{}")
            return hosts.Reply(200, body)
        return hosts.Reply(404, b"{}")


class M8Hosts(CommandBase):
    """M-8: a renamed history, `refs/heads/`, and the adapter's own repository."""

    C1 = adapter_doubles.sha_of("the commit that added the draft")
    C2 = adapter_doubles.sha_of("the commit that renamed the draft")

    def test_bitbuckets_renamed_history_names_the_commit_holding_the_manifest(self):
        import hosts
        raw = b'{"schema": "bvh.g0/1"}'
        transport = RenamedBitbucket([self.C2, self.C1],
                                     {(self.C2, MANIFEST): raw,
                                      (self.C1, "draft.json"): raw})
        host = hosts.BitbucketHost(transport, REPO, principal="gov-bot")
        first = host.first_commit_with_path("main", MANIFEST)
        self.assertEqual(first.sha, self.C2)

    def test_the_refs_heads_spelling_is_the_branch_on_both_hosts(self):
        import hosts
        github = hosts.GitHubHost(platform_double.github(self.state_doc), REPO)
        self.assertEqual(github.first_commit_with_path("refs/heads/main",
                                                       MANIFEST).sha, G0)
        raw = b'{"schema": "bvh.g0/1"}'
        transport = RenamedBitbucket([G0], {(G0, MANIFEST): raw})
        bitbucket = hosts.BitbucketHost(transport, REPO, principal="gov-bot")
        self.assertEqual(
            bitbucket.first_commit_with_path("refs/heads/main", MANIFEST).sha,
            G0)

    def test_the_fake_code_host_reads_the_platforms_own_repository(self):
        self.state_doc.repo = "acme/other"
        platform_double.save(self.state_doc, self.platform)
        code, record = self.run_pin("--repo", "acme/other")
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["repo"], "acme/other", record)
        self.assertEqual(self.rows()[0], [("acme/other", "main", G0)])


class M9Small(CommandBase):
    """M-9: the config's db, the same pin in another case, an upper-case sha."""

    def test_the_configurations_db_is_the_store_the_pin_is_written_to(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        db = elsewhere / "control.db"
        conn = state_schema.open_control(db, create=True)
        conn.close()
        self.config["db"] = str(db)
        self.write_config()
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.assertEqual(self.rows(db=db)[0], [(REPO, "main", G0)])
        self.assertEqual(self.rows()[0], [], "the default store was written")

    def test_a_repeat_pin_in_another_repo_case_is_the_same_pin(self):
        code, record = self.run_pin()
        self.assertEqual(code, 0, record)
        self.state_doc.repo = "EXAMPLE/REPO"
        platform_double.save(self.state_doc, self.platform)
        code, record = self.run_pin("--repo", "EXAMPLE/REPO")
        self.assertEqual(code, 0, record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])
        self.assertEqual(self.rows()[2], 1, "a second import event was written")

    def test_an_upper_case_sha_names_the_same_commit(self):
        code, record = self.run_pin("--sha", G0.upper())
        self.assertEqual(code, 0, record)
        self.assertEqual(record["pin"]["sha"], G0, record)
        self.assertEqual(self.rows()[0], [(REPO, "main", G0)])


class M9Rulings(TickCase):
    """M-9(a): a pin whose rulings the store never imported approves nothing."""

    def test_a_pin_without_its_rulings_holds_the_lane(self):
        _, blobs = manifest_parts()
        self.seed_base(blobs)
        import hosts
        host = hosts.GitHubHost(platform_double.github(self.state_doc), REPO)
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.import_manifest(self.conn, host, gov_kit.TARGET["repo"],
                               BASE_REF, self.checkout_sha)
        report = self.run_tick()
        self.assertEqual(self.started(report), [], report.dispatch)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], ifc.SCHEMA_REFUSED, refused[0])
        self.assertIn("D-1", refused[0]["detail"])


if __name__ == "__main__":
    unittest.main()
