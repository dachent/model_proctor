#!/usr/bin/env python3
"""BAR-B: six bar rules judge_c.md's holes 1, 3, 4, 6, 7 and 8 found unproduced.

Each class is one point and drives the shipped path — `bar_hook.Hook.tick` over a
real store, or the `bar/cli.py` verb — never a value only the test supplies: the
pipeline files the inventory reads are the repository's own, the run and the
settings are the host's answer, the ledger is a real `control.db`, and the pages
are counted through the hook's own `page` argument.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import bar_paths  # noqa: E402
from bar_paths import REPO  # noqa: E402
import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402
import interfaces as ifc  # noqa: E402
# the helpers stay in their modules: imported by name, their tests would run here
import test_gov_bar_real as real  # noqa: E402

HEAD = "a" * 40
NEXT = "b" * 40
MAIN_SETTINGS = (ifc.SettingView("owner_only_merge", "present", "owner"),)
SPRINT_SETTINGS = (ifc.SettingView("required_approvals", "present",
                                   "required: 1"),)


def repo_bytes(rel):
    return (REPO / rel).read_bytes()


class PipelineHost(real.FakeHost):
    """A host that answers the repository's own pipeline files at the base.

    Everything else is `FakeHost`'s: the PR, its run, the settings, the writes.
    The inventory a decision reads is the real `.bvh/prepush.json`, the real A/B
    manifest and the real workflow files, so a rule about "the required pipeline"
    is judged on what this repository ships, not on a fixture's copy.
    """

    REAL = ("docs/ab/manifest.json", ".bvh/prepush.json",
            ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml")

    def read_blob(self, rev, path):
        rel = str(path).replace("\\", "/")
        if rel in self.REAL:
            return repo_bytes(rel)
        return super().read_blob(rev, path)

    def pr_state(self, number):
        """The PR as the real host states it, the merge result included."""
        one = self.prs[int(number)]
        view = super().pr_state(number)
        view.merge_sha = one.merge_sha
        view.mergeable = one.mergeable
        view.head_ref = one.head_ref
        return view


#: The repository's own workflows name three jobs (`.github/workflows/ci.yml`
#: carries `suites` and `smoke`, `pinned-check.yml` carries `pinned`), and this
#: host answers the **real** files, so a green run here names all three.
REAL_JOBS = ("suites:success", "smoke:success", "pinned:success")


def a_green_run(*, head=HEAD, jobs=REAL_JOBS):
    return ifc.RunView("r1", head, "success", jobs=tuple(jobs),
                       started_at="2026-12-24T10:00:00Z")


def bed():
    """The real store, receipts and config of `test_gov_bar_real`.

    A local subclass, never a module-level one: a TestCase subclass here would
    have its inherited tests collected a second time under this module.
    """
    class Bed(real.RealInputs):
        def runTest(self):
            pass
    made = Bed()
    made.setUp()
    return made


def host_for(changed=(), *, head=HEAD, base="integration/s2", state="open",
             jobs=REAL_JOBS, settings=None):
    host = PipelineHost([real.Pr(1, head, base_ref=base, state=state)],
                        {head: (a_green_run(head=head, jobs=jobs),)},
                        settings=settings or {"integration/s2": SPRINT_SETTINGS,
                                              "main": MAIN_SETTINGS})
    host.trees[head] = "tree-head"
    host.changed = tuple(changed)
    return host


class Base(unittest.TestCase):
    def setUp(self):
        self.bed = bed()
        self.addCleanup(self.bed._tidy)
        self.pages = []

    def page(self, reason, key):
        self.pages.append((getattr(reason, "code", ""), key))
        return True

    def posted(self, key):
        return any(one[1] == key for one in self.pages)

    def tick(self, host, **over):
        import bar_hook
        import suite
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body.update(over)
        self.hook(host, body)
        return self._hook.tick()

    def hook(self, host, body=None, writer=None):
        """The shipped builder over the bed's config, kept for a second tick."""
        import bar_hook
        import suite
        if body is None:
            body = self.bed.config(host)[0]["bar"]
            body["db"] = str(self.bed.roots.db)
        self._hook = bar_hook.build({"bar": json.loads(json.dumps(body))},
                                    host=host, conn=self.bed.conn,
                                    writer=writer or suite.Writer(),
                                    ledger=self.bed.conn,
                                    page=self.page, posted=self.posted,
                                    state_root=str(self.bed.roots.state))
        return self._hook

    def answer(self, report, number=1):
        return dict((one["number"], one) for one in report["prs"])[number]


class Pipeline(Base):
    """Hole 1 (MRG-1): a PR that edits CI or a script a required job calls."""

    def ruling(self, *paths, text=None):
        """An owner's own ruling that names these T3 paths (the register's row)."""
        import ledger
        body = text or ("the owner allows %s for this sprint"
                        % ", ".join(paths))
        digest = ledger.text_hash(body)
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("R-1", "scope", body, digest, "OS-1", "owner", 1,
             "2026-12-24T10:00:00Z"))
        self.bed.conn.commit()

    def test_a_pr_editing_the_required_pipeline_is_refused(self):
        # the owner's ruling covers the T3 path (a scope exception); the
        # pipeline the ruling was not written for is still not the owner's to edit
        self.bed.receipt("tree-head")
        self.ruling("scripts/scope_gate.sh")
        host = host_for(("scripts/scope_gate.sh",))
        one = self.answer(self.tick(host))
        self.assertIn("pipeline_edit", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertEqual(host.writes, [])

    def test_the_workflow_file_itself_is_the_pipeline_too(self):
        self.bed.receipt("tree-head")
        self.ruling(".github/workflows/ci.yml")
        host = host_for((".github/workflows/ci.yml",))
        one = self.answer(self.tick(host))
        self.assertIn("pipeline_edit", one["codes"], one)
        self.assertEqual(host.writes, [])

    def test_a_pr_that_edits_nothing_the_jobs_run_is_approved(self):
        self.bed.receipt("tree-head")
        host = host_for(("docs/ONBOARDING.md",))
        one = self.answer(self.tick(host))
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")


class MissingJob(unittest.TestCase):
    """Hole 3 (MRG-2): a required CI job with no manifest step is red, not skipped."""

    FILES = ("docs/ab/manifest.json", ".bvh/prepush.json",
             ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bar-b-prepush-"))
        self.addCleanup(__import__("shutil").rmtree, str(self.tmp),
                        ignore_errors=True)
        self.paths = self.tmp / "paths.json"
        self.paths.write_text(json.dumps(["docs/ONBOARDING.md"]),
                              encoding="utf-8", newline="\n")

    def root(self, drop=None):
        """The repository's own pipeline files, with one pre-push job removed."""
        for rel in self.FILES:
            target = self.tmp / "tree" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            body = (REPO / rel).read_text(encoding="utf-8")
            if drop and rel == ".bvh/prepush.json":
                one = json.loads(body)
                one["jobs"] = [row for row in one["jobs"]
                               if row["job"] != drop]
                body = json.dumps(one, indent=2) + "\n"
            target.write_text(body, encoding="utf-8", newline="\n")
        return self.tmp / "tree"

    def prepush(self, root):
        import contextlib
        import io
        import cli
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(["prepush", "--root", str(root), "--paths",
                             str(self.paths)])
        return code, json.loads(buffer.getvalue())

    def test_a_required_job_with_no_step_turns_the_check_red(self):
        code, report = self.prepush(self.root(drop="Pinned check"))
        self.assertEqual(code, 1, report)
        self.assertEqual(report["code"], "manifest_missing_job", report)
        self.assertIn("pinned", json.dumps(report), report)

    def test_the_repository_s_own_pipeline_has_every_job(self):
        code, report = self.prepush(REPO)
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"], report)


class Receipts(Base):
    """T7-C: the bar counts the governor's lane receipt, not any receipt at the tree."""

    def store(self):
        import ledger as ledger_module
        import receipt_store
        self.bed.conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?,?,?,?,?)",
            ("PROJ-1", "a ticket", "CODING", "2026-12-24T00:00:00",
             "2026-12-24T00:00:00"))
        self.bed.conn.commit()
        return receipt_store.ReceiptStore(ledger_module.Ledger(conn=self.bed.conn))

    def receipt(self, acceptance_item, ticket="PROJ-1", tree="tree-head",
                assignment="landed:" + "a" * 12, provider="code_host_run"):
        import interfaces as ifc
        return self.store().issue(ifc.Receipt(
            receipt_id="R-T7C-%d" % len(acceptance_item),
            ticket_key=ticket, acceptance_item=acceptance_item,
            assignment_id=assignment, provider_kind=provider,
            provider_id="run-1", origin="code_host_run", input_hash="a" * 40,
            artifact_hash="0" * 64, tree_hash=tree, observed_tree_hash=tree,
            terminal_status="passed", verified_tree=tree, issued_by="governor",
            issued_at="2026-12-24T10:00:00Z", usage_state="unknown",
            usage_id=None))

    def tick_with(self, changed=("docs/ONBOARDING.md",)):
        host = host_for(changed)
        return self.answer(self.tick(host)), host

    def test_an_acceptance_test_receipt_at_the_tree_is_not_the_head_s_checks(self):
        # at_receipts writes AT receipts at the base's landed tree; a lane head
        # with the same tree must not be approved on one
        self.receipt("AT-A")
        one, host = self.tick_with()
        self.assertIn("receipt_missing", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertEqual(host.writes, [])

    def test_an_item_receipt_at_the_tree_is_not_the_head_s_checks(self):
        self.receipt("the gate refuses a bad head")
        one, _host = self.tick_with()
        self.assertIn("receipt_missing", one["codes"], one)

    def test_the_governor_s_lane_receipt_approves(self):
        self.bed.receipt("tree-head")
        one, host = self.tick_with()
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")
        self.assertEqual(len(host.writes), 1)


class Merged(Base):
    """Hole 6 (MRG-1): a merged head other than the evaluated one pages."""

    def test_a_merge_at_another_head_pages_once(self):
        self.bed.receipt("tree-head")
        host = host_for(("docs/ONBOARDING.md",))
        hook = self.hook(host)
        first = self.answer(hook.tick())
        self.assertTrue(first["approved"], first)
        self.assertEqual(self.pages, [])
        # the owner merged a head the governor never evaluated
        host.prs[1].state = "merged"
        host.prs[1].head_sha = NEXT
        report = hook.tick()
        self.assertEqual(report["prs"], [])
        self.assertEqual([one[0] for one in self.pages], ["merged_head_differs"])
        hook.tick()
        self.assertEqual([one[0] for one in self.pages], ["merged_head_differs"])

    def test_a_merge_at_the_evaluated_head_pages_nothing(self):
        self.bed.receipt("tree-head")
        host = host_for(("docs/ONBOARDING.md",))
        hook = self.hook(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        host.prs[1].state = "merged"
        hook.tick()
        self.assertEqual(self.pages, [])


class Admission(Base):
    """Hole 7 (MRG-5): a PR into `main` is judged by `admission.check` in the tick."""

    def setUp(self):
        super().setUp()
        self.bed.receipt("tree-head")

    def host(self, verdict="PASS", tree="tree-head"):
        host = host_for(base="main", settings={
            "main": (ifc.SettingView("owner_only_merge", "present", "owner"),
                     ifc.SettingView("required_approvals", "present",
                                     "required: 1")),
            "integration/s2": SPRINT_SETTINGS})
        host.prs[1].head_ref = "integration/s2"
        host.prs[1].merge_sha = NEXT
        host.trees[NEXT] = tree
        if verdict is not None:
            self.verdict(verdict, tree)
        return host

    def verdict(self, word, tree):
        """A complete A/B record for this sprint, as the store states one."""
        for run, arm in (("A-1", "A"), ("A-2", "A"), ("B-1", "B")):
            self.bed.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
                (run, arm, "s2", 1 if run != "A-2" else 2,
                 "tree-main" if arm == "A" else tree, "m" * 64, "complete"))
        self.bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("V-1", "s2", "A-1", "A-2", "B-1", "tree-main", tree, 1, word, 1,
             json.dumps([]), "2026-12-24T10:00:00Z"))
        self.bed.conn.commit()

    def tick_main(self, host):
        return self.tick(host, bases=["main"])

    def test_no_verdict_gives_the_admission_no_check(self):
        host = self.host(verdict=None)
        one = self.answer(self.tick_main(host))
        self.assertIn("verdict_missing", one["codes"], one)
        self.assertFalse(one["approved"])
        self.assertEqual(host.writes, [])

    def test_a_failed_verdict_gives_the_admission_no_check(self):
        host = self.host(verdict="FAIL")
        one = self.answer(self.tick_main(host))
        self.assertIn("verdict_failed", one["codes"], one)
        self.assertEqual(host.writes, [])

    def test_a_pass_on_the_head_s_tree_approves_the_admission(self):
        host = self.host()
        one = self.answer(self.tick_main(host))
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")
        self.assertEqual(len(host.writes), 1)

    def test_a_head_of_another_branch_gets_no_check(self):
        host = self.host()
        host.prs[1].head_ref = "step/99"
        one = self.answer(self.tick_main(host))
        self.assertIn("source_not_registered", one["codes"], one)
        self.assertEqual(host.writes, [])


class Override(Base):
    """Hole 8 (CFG-2): the owner override names the account in the record."""

    def owner_approval(self, host, account="owner-acct", head=HEAD):
        host.approved["k-ours"] = (1, head, account)

    def test_the_outcome_row_names_the_override_and_its_account(self):
        self.bed.receipt("tree-head")
        host = host_for(("docs/ONBOARDING.md",))
        self.owner_approval(host)
        one = self.answer(self.tick(host))
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["necessity"], "owner_override")
        self.assertEqual(one["override"], ["owner-acct"])

    def test_the_shipped_check_verb_prints_it(self):
        import contextlib
        import io
        import cli
        import suite
        scene = suite.clean(approvals=["owner-acct"])
        self.path = Path(tempfile.mkdtemp(prefix="bar-b-scene-")) / "scene.json"
        self.path.write_text(json.dumps(scene), encoding="utf-8", newline="\n")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(["check", "--scene", str(self.path)])
        document = json.loads(buffer.getvalue())
        self.assertEqual(code, 0, document)
        self.assertEqual(document["necessity"], "owner_override")
        self.assertEqual(document["override"], ["owner-acct"])

    def test_the_governor_s_own_vote_names_no_override(self):
        self.bed.receipt("tree-head")
        host = host_for(("docs/ONBOARDING.md",))
        one = self.answer(self.tick(host))
        self.assertEqual(one["necessity"], "governor_required")
        self.assertEqual(one["override"], [])


class TierRules(Base):
    """RULES COU-1: the project's tier rows reach the bar, at merge, from the config."""

    CONFIG = {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "project": "DEMO",
                    "statuses": {"workable": ["CODING", "READY"],
                                 "done": ["DONE"], "held": ["BLOCKED"]}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["DEMO-1", "DEMO-2"]},
        "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
        "verification": {"trusted_commands": [["make"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "settings": {"release_refs": ["refs/heads/release/*"]},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                        "publish": {"surfaces": ["plan"]}},
    }

    def project(self, extend=None):
        """A real project config file; `extend` adds the tier rows when given."""
        import project_config
        body = json.loads(json.dumps(TierRules.CONFIG))
        if extend is not None:
            body["path_classes"] = {"extend": extend}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return str(path)

    def platform(self, *, vendor=True):
        """The platform double's state, seeded with the repository's pipeline."""
        import platform_double
        state = platform_double.platform()
        for name, rel in (("blob-prepush", ".bvh/prepush.json"),
                          ("blob-manifest", "docs/ab/manifest.json"),
                          ("blob-ci", ".github/workflows/ci.yml"),
                          ("blob-pinned", ".github/workflows/pinned-check.yml")):
            state.blobs[name] = repo_bytes(rel)
            state.trees["tree-base"][rel] = name
            state.trees["tree-head"][rel] = name
        if vendor:
            state.blobs["blob-vendor"] = b"a vendor drop\n"
            state.trees["tree-head"]["vendor/lib.py"] = "blob-vendor"
        state.branches["step/1"] = platform_double.HEAD_SHA
        state.add_pr("step/1", platform_double.BASE_BRANCH, "a change",
                     "Tier: T1\nData: repo_code\nUndo: <=2\n")
        state.runs[platform_double.RUN_ONE]["jobs"] = [
            {"name": "suites", "conclusion": "success"},
            {"name": "smoke", "conclusion": "success"},
            {"name": "pinned", "conclusion": "success"}]
        state.runs.pop(platform_double.RUN_TWO, None)
        return state

    def hook(self, state, project):
        import bar_hook
        import hosts
        import platform_double
        import suite
        host = hosts.build("github", platform_double.github(state),
                           platform_double.REPO,
                           principal=platform_double.APP,
                           owner=platform_double.APP)
        body = {"bases": [platform_double.BASE_BRANCH],
                "refs": [platform_double.BASE_BRANCH],
                "expected": {platform_double.BASE_BRANCH: {"pr_only": "present"}},
                "accounts": {"agent": ["gh:11"], "owner": ["gh:12"],
                             "governor": ["gh-app:svc-bvh-gov"]},
                "account": "gh-app:svc-bvh-gov", "settle": 30,
                "path_classes": project}
        return bar_hook.build({"bar": body}, host=host, conn=self.bed.conn,
                              writer=suite.Writer(), ledger=self.bed.conn,
                              page=self.page, posted=self.posted,
                              state_root=str(self.bed.roots.state))

    def test_the_project_row_makes_the_change_t3_and_it_is_not_approved(self):
        self.bed.receipt("tree-head")
        state = self.platform()
        project = self.project([{"tier": "T3", "pattern": "^vendor/"}])
        report = self.hook(state, project).tick()
        one = self.answer(report)
        self.assertIn("tier_retiered", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertEqual(state.calls and [one for one in state.calls
                                          if one[0] == "POST"], [])

    def test_without_the_row_the_same_change_is_approved(self):
        self.bed.receipt("tree-head")
        state = self.platform()
        report = self.hook(state, self.project()).tick()
        one = self.answer(report)
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")


class Expiry(Base):
    """MRG-4: the tick calls the register's own expiry writer once."""

    def grant(self, grant_id="G-1", expires="2000-01-01T00:00:00"):
        self.bed.conn.execute(
            "INSERT INTO grants(id, scope, state, source_id, source_kind, "
            "expires_at, created_at) VALUES(?,?,?,?,?,?,?)",
            (grant_id, "s2", "active", "github:comment:1", "owner_comment",
             expires, "2000-01-01T00:00:00"))
        self.bed.conn.commit()

    def test_a_grant_past_its_expiry_is_ended_by_the_tick(self):
        self.bed.receipt("tree-head")
        self.grant()
        report = self.tick(host_for(("docs/ONBOARDING.md",)))
        self.assertEqual(report["expiry"]["ended"], ["G-1"], report["expiry"])
        row = self.bed.conn.execute(
            "SELECT state FROM grants WHERE id='G-1'").fetchone()
        self.assertEqual(row[0], "expired")
        events = self.bed.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='grant' AND "
            "entity_id='G-1' AND state_to='expired'").fetchone()[0]
        self.assertEqual(events, 1)

    def test_a_grant_still_in_force_is_left_alone(self):
        self.bed.receipt("tree-head")
        self.grant(expires="2999-01-01T00:00:00")
        report = self.tick(host_for(("docs/ONBOARDING.md",)))
        self.assertEqual(report["expiry"]["ended"], [])
        row = self.bed.conn.execute(
            "SELECT state FROM grants WHERE id='G-1'").fetchone()
        self.assertEqual(row[0], "active")


class Scope(Base):
    """J-c's Q10: the PR's diff against the owner's ruled scope of its ticket."""

    def project(self, keys=("DEMO-1",)):
        import project_config
        body = json.loads(json.dumps(TierRules.CONFIG))
        body["selection"] = {"keys": list(keys)}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return str(path)

    def ruling(self, text="SCOPE DEMO-1: docs/**",
               source="github:comment:12", ruling_id="R-scope-1"):
        import ledger
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (ruling_id, "scope", text, ledger.text_hash(text), source, "owner",
             1, "2026-12-24T10:00:00"))
        self.bed.conn.commit()

    def host(self, changed):
        host = PipelineHost([real.Pr(1, HEAD)], {HEAD: (a_green_run(),)},
                            settings={"integration/s2": SPRINT_SETTINGS,
                                      "main": MAIN_SETTINGS})
        host.trees[HEAD] = "tree-head"
        host.changed = tuple(changed)
        host.check["message"] = ("a change\nTier: T1\nData: repo_code\n"
                                 "Undo: <=2\n\nDEMO-1")
        return host

    def tick_scope(self, changed):
        self.bed.receipt("tree-head")
        self.scope_host = self.host(changed)
        return self.tick(self.scope_host, project=self.project())

    def test_a_path_outside_the_ruled_scope_is_not_approved(self):
        self.ruling()
        one = self.answer(self.tick_scope(("vendor/lib.py", "src.py")))
        self.assertIn("scope_outside", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertIsNone(one["attempt"])
        self.assertEqual(self.scope_host.writes, [])

    def test_a_path_inside_the_ruled_scope_is_approved(self):
        self.ruling()
        one = self.answer(self.tick_scope(("docs/notes.md",)))
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")
        self.assertEqual(one["scope"]["ticket"], "DEMO-1")

    def test_no_ruling_is_refused(self):
        # J-4: the ticket has no owner scope ruling, so no path is ruled; the
        # bar refuses by that name instead of judging the diff with no scope
        one = self.answer(self.tick_scope(("vendor/lib.py", "src.py")))
        self.assertIn("scope_ruling_missing", one["codes"], one)
        self.assertFalse(one["approved"], one)


class Missing(Base):
    """n19: a stated 404 is "no manifest at base"; anything else is unreadable."""

    def host(self, *, fails, absent=()):
        import hosts
        host = PipelineHost([real.Pr(1, HEAD)], {HEAD: (a_green_run(),)},
                            settings={"integration/s2": SPRINT_SETTINGS,
                                      "main": MAIN_SETTINGS})
        host.trees[HEAD] = "tree-head"
        host.changed = ("docs/ONBOARDING.md",)
        inner = host.read_blob

        def read_blob(rev, path):
            rel = str(path).replace("\\", "/")
            if rel in absent:
                raise hosts.NotThere("read_blob", "%s: the platform states 404"
                                     % rel)
            if rel == fails:
                raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host answered 503")
            return inner(rev, path)

        host.read_blob = read_blob
        return host

    def codes(self, host):
        self.bed.receipt("tree-head")
        one = self.answer(self.tick(host))
        return one["codes"]

    def test_a_stated_404_at_the_manifest_is_inventory_missing(self):
        self.assertIn("inventory_missing",
                      self.codes(self.host(fails=None,
                                           absent=("docs/ab/manifest.json",))))

    def test_a_5xx_at_the_manifest_is_inventory_unreadable(self):
        codes = self.codes(self.host(fails="docs/ab/manifest.json"))
        self.assertIn("inventory_unreadable", codes)
        self.assertNotIn("inventory_missing", codes)

    def test_a_5xx_at_the_prepush_file_is_the_same_split(self):
        codes = self.codes(self.host(fails=".bvh/prepush.json"))
        self.assertIn("inventory_unreadable", codes)
        self.assertNotIn("inventory_missing", codes)

    def test_a_stated_404_at_the_prepush_file_is_absence_not_a_failed_read(self):
        # the workflow-to-file map lives in that file, so a project without it
        # has no readable job list either way; the split is the reason carried:
        # the 5xx names the host's failure, the 404 names the absent map.
        import inventory

        absent = inventory.read(
            self.host(fails=None, absent=(".bvh/prepush.json",)),
            "integration/s2")
        self.assertTrue(absent.problems)
        self.assertEqual({one.code for one in absent.problems},
                         {"inventory_unreadable"})
        self.assertTrue(any("no file stands for it" in one.detail
                            for one in absent.problems),
                        [one.detail for one in absent.problems])
        with self.assertRaises(inventory.InventoryRefused) as caught:
            inventory.read(self.host(fails=".bvh/prepush.json"),
                           "integration/s2")
        self.assertEqual(caught.exception.code, "inventory_unreadable")
        self.assertIn("503", str(caught.exception))


class Trees(Base):
    """n19: a host that states no tree (Bitbucket) over a real checkout."""

    def setUp(self):
        super().setUp()
        import subprocess
        self.repo = self.bed.roots.tmp / "checkout"
        self.repo.mkdir()

        def git(*args):
            done = subprocess.run(
                ["git", "-C", str(self.repo), "-c", "user.email=t@example.invalid",
                 "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
                capture_output=True, text=True, timeout=120)
            if done.returncode != 0:
                raise AssertionError("fixture: git %s: %s" % (args, done.stderr))
            return done.stdout.strip()

        git("init", "-q")
        (self.repo / "notes.md").write_text("base\n", encoding="utf-8",
                                           newline="\n")
        git("add", "-A")
        git("commit", "-qm", "base")
        self.base_sha = git("rev-parse", "HEAD")
        self.base_tree = git("rev-parse", "HEAD^{tree}")
        (self.repo / "notes.md").write_text("the change\n", encoding="utf-8",
                                           newline="\n")
        git("add", "-A")
        git("commit", "-qm", "the change")
        self.head_sha = git("rev-parse", "HEAD")
        self.head_tree = git("rev-parse", "HEAD^{tree}")

    def state(self):
        import platform_double
        state = platform_double.platform()
        state.branches[platform_double.BASE_BRANCH] = self.base_sha
        state.branches["step/1"] = self.head_sha
        state.commits[self.base_sha] = {"tree": "tree-base", "message": "base",
                                        "parents": []}
        state.commits[self.head_sha] = {"tree": "tree-head",
                                        "message": "the change\nTier: T1\n"
                                                   "Data: repo_code\nUndo: <=2\n",
                                        "parents": [self.base_sha]}
        pipeline = {".bvh/prepush.json": "blob-prepush",
                    "docs/ab/manifest.json": "blob-manifest",
                    ".github/workflows/ci.yml": "blob-ci",
                    ".github/workflows/pinned-check.yml": "blob-pinned"}
        state.trees["tree-base"] = dict({"notes.md": "blob-base"}, **pipeline)
        state.trees["tree-head"] = dict({"notes.md": "blob-head"}, **pipeline)
        state.blobs["blob-base"] = b"base\n"
        state.blobs["blob-head"] = b"the change\n"
        for blob, rel in (("blob-prepush", ".bvh/prepush.json"),
                          ("blob-manifest", "docs/ab/manifest.json"),
                          ("blob-ci", ".github/workflows/ci.yml"),
                          ("blob-pinned", ".github/workflows/pinned-check.yml")):
            state.blobs[blob] = repo_bytes(rel)
        state.add_pr("step/1", platform_double.BASE_BRANCH, "a change", "")
        state.runs[platform_double.RUN_ONE]["sha"] = self.head_sha
        state.runs[platform_double.RUN_ONE]["jobs"] = [
            {"name": "suites", "conclusion": "success"},
            {"name": "smoke", "conclusion": "success"},
            {"name": "pinned", "conclusion": "success"}]
        state.runs.pop(platform_double.RUN_TWO, None)
        return state

    def hook(self, state, *, checkout=True, admission=False):
        import bar_hook
        import hosts
        import platform_double
        import suite
        base = "main" if admission else platform_double.BASE_BRANCH
        host = hosts.build("bitbucket", self.transport(state),
                           platform_double.REPO,
                           principal="acc-gov", owner="owner-acct")
        body = {"bases": [base], "refs": [base], "db": str(self.bed.roots.db),
                "expected": {base: {"required_checks": "present"}},
                "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                             "governor": ["acc-gov"]},
                "account": "acc-gov", "settle": 30, "sprint": "s2"}
        if checkout:
            body["repo_checkout"] = str(self.repo)
        return bar_hook.build({"bar": body}, host=host, conn=self.bed.conn,
                              writer=suite.Writer(), ledger=self.bed.conn,
                              page=self.page, posted=self.posted,
                              state_root=str(self.bed.roots.state))

    def transport(self, state):
        """The Bitbucket double, plus the platform's own 'approvals to merge'.

        The bar's rule count is `required_approvals`, which Bitbucket states as a
        `require_approvals_to_merge` restriction; the double states the
        default-reviewer one instead, so the test's platform answers both — the
        rule's number is the platform's own statement, not a bar default.
        """
        import json as json_module
        import platform_double
        inner = platform_double.bitbucket(state)

        def answer(method, url, headers, payload=b""):
            reply = inner(method, url, headers, payload)
            if method == "GET" and "/branch-restrictions" in url                     and reply.status == 200:
                rows = list(json_module.loads(reply.body))
                tail = url.partition("/branch-restrictions/")[2]
                ref = tail.split("?")[0]
                rows.append({"kind": "require_approvals_to_merge",
                             "pattern": ref, "branch_match_kind": "exact",
                             "value": 1})
                return platform_double.Answer(200, rows)
            return reply

        return answer

    def test_a_train_pr_is_approved_over_the_checkout(self):
        state = self.state()
        self.bed.receipt(self.head_tree)
        one = self.answer(self.hook(state).tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved")

    def test_a_hotfix_into_main_without_a_verdict_is_refused(self):
        """r36 (4): a hotfix into main is an admission and needs the verdict; the
        break-glass merge is the owner's own, never the bar's."""
        state = self.state()
        self.bed.receipt(self.head_tree)
        state.branches["main"] = self.base_sha
        number = next(iter(state.prs))
        state.prs[number]["base_ref"] = "main"
        state.prs[number]["base"] = self.base_sha
        state.prs[number]["head_ref"] = "integration/s2"
        one = self.answer(self.hook(state, admission=True).tick())
        self.assertFalse(one["approved"], one)
        self.assertTrue({"verdict_missing", "ab_verdict_missing"}
                        & set(one["codes"]), one)

    def admission(self, state):
        state.branches["main"] = self.base_sha
        number = next(iter(state.prs))
        state.prs[number]["base_ref"] = "main"
        state.prs[number]["base"] = self.base_sha
        state.prs[number]["head_ref"] = "integration/s2"
        self.verdict(state)
        return number

    def test_an_admission_reads_its_tree_from_the_checkout(self):
        # the head's tree is git's own object: the read names no unread tree,
        # and no tree rule refuses. The one refusal left is the platform's own
        # state — Bitbucket states no merge result for an open pull request, so
        # the merge-result half of the admission is `merge_pending`, named.
        state = self.state()
        self.bed.receipt(self.head_tree)
        self.admission(state)
        one = self.answer(self.hook(state, admission=True).tick())
        self.assertNotIn("tree_unread", one["codes"], one)
        self.assertNotIn("tree_not_tested", one["codes"], one)
        self.assertEqual(one["codes"], ["merge_pending"], one)
        self.assertEqual(one["admission"]["tested_tree"], self.head_tree)

    def verdict(self, state):
        for run, arm in (("A-1", "A"), ("A-2", "A"), ("B-1", "B")):
            self.bed.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
                (run, arm, "s2", 1 if run != "A-2" else 2,
                 self.base_tree if arm == "A" else self.head_tree,
                 "m" * 64, "complete"))
        self.bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("V-1", "s2", "A-1", "A-2", "B-1", self.base_tree, self.head_tree, 1,
             "PASS", 1, json.dumps([]), "2026-12-24T10:00:00Z"))
        self.bed.conn.commit()

    def test_without_a_checkout_the_admission_is_refused_by_name(self):
        state = self.state()
        self.bed.receipt(self.head_tree)
        state.branches["main"] = self.base_sha
        number = next(iter(state.prs))
        state.prs[number]["base_ref"] = "main"
        state.prs[number]["base"] = self.base_sha
        state.prs[number]["head_ref"] = "integration/s2"
        self.verdict(state)
        one = self.answer(self.hook(state, checkout=False, admission=True).tick())
        self.assertFalse(one["approved"], one)
        self.assertIn("tree_not_tested", one["codes"], one)
        self.assertIn("repo_checkout", json.dumps(one), one)


class Moved(Base):
    """r20 (4, second half): a 200 that still states the old head cannot be told
    apart inside one call -- the limit -- and the **next** tick sees the moved
    head and withdraws what that stale read approved."""

    def test_the_tick_after_a_stale_read_withdraws_the_approval(self):
        self.bed.receipt("tree-head")
        host = host_for()
        first = self.answer(self.hook_tick(host))
        self.assertTrue(first["approved"], first)
        # the replica catches up: the pull request stands on another head that
        # nobody evaluated
        moved = "c" * 40
        host.prs[1].head_sha = moved
        host.trees[moved] = "tree-head"
        one = self.answer(self.hook_tick(host))
        self.assertFalse(one["approved"], one)
        self.assertEqual(host.approved, {},
                         "the approval of the old head stood: %s" % (host.approved,))
        self.assertEqual([row["state"] for row in one["stale_revoked"]],
                         ["revoked"], one)

    def hook_tick(self, host):
        import bar_hook
        import suite
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        self.hook(host, body)
        return self._hook.tick()


if __name__ == "__main__":
    unittest.main()
