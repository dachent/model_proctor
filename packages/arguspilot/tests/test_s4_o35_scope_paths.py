#!/usr/bin/env python3
"""S4-O35 W-2: one path spelling before the protected check; no ticket is no skip.

J-4 residual (a): a wildcard (`SCOPE DEMO-1: **`) must not reach a verification
file, a workflow or a frozen file through a case, `./` or `//` spelling. The
path is normalised once (case, `./`, `//`, `\`) before the protected check and
the literal-name compare.

J-4 residual (b): a pull request into a watched base whose own texts name no
ticket is judged by its lane's ticket (the branch `step/<lane>` of the
governor's targets) and refused by name when no lane names one -- never
approved with no scope.

The nodes are the shipped `bar_hook.Hook.tick()` over the real store, as
`test_s4_o25_scope.Bar` drives it.

Run: python -m unittest test_s4_o35_scope_paths -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_bar_b  # noqa: E402


class Base(test_bar_b.Base):
    """The bar's real bed: the shipped builder over the real store, as O25's Bar."""

    def project(self, keys=("DEMO-1",)):
        import project_config
        body = json.loads(json.dumps(test_bar_b.TierRules.CONFIG))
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

    def host(self, changed, *, ticket_word=None):
        host = test_bar_b.PipelineHost(
            [test_bar_b.real.Pr(1, test_bar_b.HEAD)],
            {test_bar_b.HEAD: (test_bar_b.a_green_run(),)},
            settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                      "main": test_bar_b.MAIN_SETTINGS})
        host.trees[test_bar_b.HEAD] = "tree-head"
        host.changed = tuple(changed)
        message = "a change\nTier: T1\nData: repo_code\nUndo: <=2"
        if ticket_word:
            message += "\n\n" + ticket_word
        host.check["message"] = message
        return host

    def tick(self, host, *, targets=None, **over):
        import bar_hook
        import suite
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body.update(over)
        config = {"bar": json.loads(json.dumps(body))}
        if targets is not None:
            config["targets"] = json.loads(json.dumps(targets))
        self._hook = bar_hook.build(
            config, host=host, conn=self.bed.conn,
            writer=suite.Writer(), ledger=self.bed.conn, page=self.page,
            posted=self.posted, state_root=str(self.bed.roots.state))
        return self._hook.tick()


class ProtectedPaths(Base):
    """J-4 residual (a): one spelling, then the protected check."""

    def test_uppercase_dot_and_doubled_spellings_do_not_reach_protected_files(self):
        self.ruling("SCOPE DEMO-1: **")
        spellings = (
            "CONFTEST.PY", "Conftest.py", "PyProject.toml", "foo.PTH",
            ".GITHUB/workflows/ci.yml", ".github/Workflows/ci.yml",
            "./.github/workflows/ci.yml", ".github//workflows/ci.yml",
            "CORE/state_schema.py", "core/State_Schema.py",
            "./core/state_schema.py", "core//state_schema.py",
        )
        for changed in spellings:
            with self.subTest(changed=changed):
                self.bed.receipt("tree-head")
                host = self.host((changed,), ticket_word="DEMO-1")
                one = self.answer(self.tick(host, project=self.project()))
                self.assertIn("scope_outside", one["codes"], (changed, one))
                self.assertFalse(one["approved"], (changed, one))
                self.assertEqual(host.writes, [], changed)

    def test_a_scope_that_names_the_file_literally_still_reaches_it(self):
        self.ruling("SCOPE DEMO-1: conftest.py")
        self.bed.receipt("tree-head")
        host = self.host(("conftest.py",), ticket_word="DEMO-1")
        one = self.answer(self.tick(host, project=self.project()))
        self.assertNotIn("scope_outside", one["codes"], one)


class TicketOfTheLane(Base):
    """J-4 residual (b): the head's ticket, else its lane's, else a refusal."""

    LANE = [{"key": "t-1", "lane": "1", "repo": "example/repo",
             "tracker_ticket": "DEMO-1", "base_ref": "integration/s2",
             "data_policy": {"scan": "secret-engine/v1", "fail_closed": True}}]

    def test_a_pr_with_no_ticket_and_no_lane_ticket_is_refused_not_skipped(self):
        self.bed.receipt("tree-head")
        host = self.host(("docs/a.md",), ticket_word=None)
        one = self.answer(self.tick(host, project=self.project()))
        self.assertFalse(one["approved"], one)
        self.assertIn("scope_ticket_missing", one["codes"], one)
        self.assertEqual(host.writes, [], one)

    def test_the_lanes_ticket_judges_the_pr_whose_texts_name_no_ticket(self):
        self.ruling("SCOPE DEMO-1: docs/**")
        self.bed.receipt("tree-head")
        host = self.host(("src/not_ruled.py",), ticket_word=None)
        one = self.answer(self.tick(host, project=self.project(),
                                    targets=self.LANE))
        self.assertIn("scope_outside", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertEqual(host.writes, [], one)

    def test_the_lanes_ticket_admits_a_path_the_scope_rules(self):
        self.ruling("SCOPE DEMO-1: docs/**")
        self.bed.receipt("tree-head")
        host = self.host(("docs/a.md",), ticket_word=None)
        one = self.answer(self.tick(host, project=self.project(),
                                    targets=self.LANE))
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["scope"]["ticket"], "DEMO-1", one)


if __name__ == "__main__":
    unittest.main()
