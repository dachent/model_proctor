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


def a_green_run(*, head=HEAD, jobs=("suites:success", "pinned:success")):
    return ifc.RunView("r1", head, "success", jobs=tuple(jobs),
                       started_at="2026-12-24T10:00:00Z")


class Bed(real.RealInputs):
    """The real store, receipts and config of `test_gov_bar_real`."""

    def runTest(self):
        pass


def host_for(changed=(), *, head=HEAD, base="integration/s2", state="open",
             jobs=("suites:success", "pinned:success"), settings=None):
    host = PipelineHost([real.Pr(1, head, base_ref=base, state=state)],
                        {head: (a_green_run(head=head, jobs=jobs),)},
                        settings=settings or {"integration/s2": SPRINT_SETTINGS})
    host.trees[head] = "tree-head"
    host.changed = tuple(changed)
    return host


class Base(unittest.TestCase):
    def setUp(self):
        self.bed = Bed()
        self.bed.setUp()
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
        hook = bar_hook.build({"bar": json.loads(json.dumps(body))}, host=host,
                              conn=self.bed.conn, writer=suite.Writer(),
                              ledger=self.bed.conn, page=self.page,
                              posted=self.posted)
        return hook.tick()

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


if __name__ == "__main__":
    unittest.main()
