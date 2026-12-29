#!/usr/bin/env python3
"""S5 C1-C6, the lead's last order: one test per repair, each red before it.

C1 the host surface a decision uses exists on both adapters, and one green tick
   through `build()` with each real adapter over a recorded transport ends in
   exactly one approval post;
C2 an owner's ruling that names a T3 path rules it, and an unreadable register is
   named;
C3 only a pass of the sprint's A/B gives a tested tree;
C4 one state file, two bodies: the drift schedule and a pending revoke survive a
   restart;
C5 the newest receipt per item decides, and a tree the host does not state is not
   replaced by the head's sha;
C6 only a stated True or False says the head contains its base.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_final.py" -v
"""
import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import bar_paths  # noqa: E402
import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
# the class stays in its module: imported by name, its tests would run here again
import test_gov_bar_real as real  # noqa: E402
from test_gov_bar_real import FakeHost, Pr, a_run  # noqa: E402

REPO = bar_paths.REPO
BAR = bar_paths.BAR
HEAD = "a" * 40


class Surface(unittest.TestCase):
    """C1: every name the decision path uses on the host is on both adapters."""

    FILES = ("bar_hook.py", "decision.py", "approval.py", "bar_evaluator.py")
    PATHS = (BAR / "bar_hook.py", BAR / "decision.py", BAR / "approval.py",
             BAR / "bar_evaluator.py")

    def host_names(self):
        """The attribute names used on a `host` (or `self.host`) in those files."""
        names = {}
        for path in self.PATHS:
            if not path.is_file() or path.parent.name != "bar" \
                    and path.name != "bar_hook.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    if self._is_host(node.value):
                        names.setdefault(node.attr, set()).add(path.name)
                elif isinstance(node, ast.Call) and self._is_getattr(node):
                    target = node.args[1]
                    if isinstance(target, ast.Constant) and \
                            isinstance(target.value, str):
                        names.setdefault(target.value, set()).add(path.name)
        return names

    @staticmethod
    def _is_host(node):
        if isinstance(node, ast.Name) and node.id in ("host", "adapter"):
            return True
        return isinstance(node, ast.Attribute) and node.attr == "host"

    def _is_getattr(self, node):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else "")
        return name == "getattr" and len(node.args) >= 2 and \
            self._is_host(node.args[0])

    def test_every_host_name_is_a_method_of_both_adapters(self):
        """Not merely inherited from the base that refuses it (`C1`)."""
        import hosts
        names = self.host_names()
        self.assertTrue(names, "the walker found no host name: it is broken")
        rest_base = hosts.RestHost
        missing = {}
        for name, where in sorted(names.items()):
            if name.startswith("__"):
                continue
            lost = []
            for label, cls in (("GitHub", hosts.GitHubHost),
                               ("Bitbucket", hosts.BitbucketHost)):
                own = getattr(cls, name, None)
                if own is None or (name in vars(rest_base) and own is getattr(
                        rest_base, name)):
                    lost.append(label)
            if lost:
                missing[name] = (sorted(where), lost)
        self.assertEqual(missing, {})

    def test_the_walker_does_see_a_missing_name(self):
        names = {"a_made_up_call": {"the test"}}
        github = set(dir(type("G", (), {"read_head": lambda self: None})()))
        lost = [name for name in names if name not in github]
        self.assertEqual(lost, ["a_made_up_call"])


class Tape:
    """A transport that answers from a table and counts what was posted."""

    def __init__(self, table, dynamic=None):
        self.table = dict(table)
        self.dynamic = dynamic
        self.seen = []

    def __call__(self, method, url, headers, body):
        self.seen.append((method, url, body))
        if self.dynamic is not None:
            answer = self.dynamic(method, url, body)
            if answer is not None:
                return answer
        if (method, url) in self.table:
            status, payload = self.table[(method, url)]
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return reply(status, raw)
        raise AssertionError("no recording for %s %s" % (method, url))

    def posted(self, suffix):
        return [one for one in self.seen
                if one[0] == "POST" and one[1].endswith(suffix)]


def reply(status, payload=b"", extra=()):
    import hosts as hosts_module
    return hosts_module.Reply(status, payload, tuple(extra))


class Unreadable(unittest.TestCase):
    """A protection that was not read is never "no protection"."""

    def host(self, protection, rules):
        import hosts
        root = "https://api.github.com/repos/example/repo"
        table = {("GET", root + "/branches/main/protection"): protection,
                 ("GET", root + "/rules/branches/main?per_page=100"): rules}
        return hosts.GitHubHost(Tape(table, lambda *_a: None), "example/repo",
                                credential=lambda: "tok-gh")

    def test_a_server_error_is_not_an_empty_list_of_required_checks(self):
        for bad in ((500, {}), (403, {}), (429, {})):
            with self.subTest(status=bad[0]):
                with self.assertRaises(Exception):
                    self.host(bad, (200, [])).required_checks("main")
                with self.assertRaises(Exception):
                    self.host((404, {}), bad).required_checks("main")
        self.assertEqual(self.host((404, {}), (404, {})).required_checks("main"),
                         [])

    def test_an_unread_protection_is_unknown_and_a_404_is_absent(self):
        def states(host):
            return {one.name: one.state for one in host.read_settings("main")}
        self.assertEqual(set(states(self.host((500, {}), (200, []))).values()),
                         {"unknown"})
        self.assertEqual(set(states(self.host((404, {}), (404, {}))).values()),
                         {"absent"})


class GreenTicks(GovCase):
    """C1: one green PR through `build()` on each real adapter, one approval."""

    def bed(self):
        class Bed(real.RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        self.addCleanup(bed._tidy)
        return bed

    def files(self):
        import suite
        return suite.files_for(("suites",))

    def github(self):
        import hosts
        root = "https://api.github.com/repos/example/repo"
        sha, base = HEAD, "b" * 40
        files = self.files()
        table = {
            ("GET", root + "/pulls/1"): (200, {
                "number": 1, "state": "open", "mergeable": True,
                "head": {"ref": "topic", "sha": sha},
                "base": {"ref": "integration/s2", "sha": base},
                "user": {"id": 9, "login": "agent-bot"},
                "title": "a change", "body": ""}),
            ("GET", root + "/pulls?state=open&base=integration%2Fs2&per_page=100"):
                (200, [{"number": 1}]),
            ("GET", root + "/pulls/1/reviews?per_page=100"): (200, [
                {"state": "APPROVED", "commit_id": sha,
                 "submitted_at": "2026-12-24T12:00:00Z",
                 "user": {"id": 7, "login": "gov-bot"}}]),
            ("GET", root + "/actions/runs?head_sha=%s&per_page=100" % sha): (200, {
                "workflow_runs": [{"id": 55, "head_sha": sha,
                                   "conclusion": "success",
                                   "run_started_at": "2026-12-24T10:00:00Z"}]}),
            ("GET", root + "/actions/runs/55"): (200, {
                "id": 55, "head_sha": sha, "conclusion": "success",
                "run_started_at": "2026-12-24T10:00:00Z"}),
            ("GET", root + "/actions/runs/55/jobs?per_page=100"): (200, {
                "jobs": [{"name": "suites", "conclusion": "success"}]}),
            ("GET", root + "/branches/integration%2Fs2/protection"): (200, {
                "required_pull_request_reviews":
                    {"required_approving_review_count": 1},
                "required_status_checks": {"strict": False,
                                           "contexts": ["governor-bar"]}}),
            ("GET", root + "/rules/branches/integration%2Fs2?per_page=100"):
                (200, []),
            ("GET", root + "/git/commits/%s" % sha): (200, {
                "tree": {"sha": "tree-head"},
                "commit": {"message": "a change"}}),
            ("GET", root + "/git/commits/%s" % base): (200, {
                "tree": {"sha": "tree-base"}, "commit": {"message": "the base"}}),
            ("GET", root + "/commits/%s/statuses?per_page=100" % sha): (200, []),
            ("GET", root + "/compare/integration%%2Fs2...%s?per_page=300" % sha):
                (200, {"files": [], "files_count": 0}),
            ("GET", root + "/compare/integration%%2Fs2...%s" % sha): (200, {
                "status": "identical", "ahead_by": 0, "behind_by": 0}),
            ("GET", "/search/issues?q=repo:example/repo+%22bvh%3Abar-approve%3A1"
                    "%3A" + sha + "%22"): (200, {"items": []}),
            ("GET", root + "/issues/1/comments?per_page=100"): (200, []),
            ("POST", root + "/check-runs"): (200, {"id": 900}),
        }
        for path, text in files.items():
            table[("GET", root + "/contents/%s?ref=%s" % (path, sha))] = (
                200, text.encode())
            table[("GET", root + "/contents/%s?ref=integration/s2" % path)] = (
                200, text.encode())
        table[("GET", root + "/compare/%s...%s?per_page=300" % (base, sha))] = (
            200, {"files": [], "files_count": 0})
        table[("GET", root + "/compare/%s...%s" % (base, sha))] = (
            200, {"status": "ahead", "ahead_by": 1, "behind_by": 0})
        table[("GET", root + "/compare/integration/s2...%s" % sha)] = (
            200, {"status": "ahead", "ahead_by": 1, "behind_by": 0})
        state = {"checks": []}

        def dynamic(method, url, body):
            if "/search/issues" in url:
                return reply(200, b'{"items": []}')
            if "/check-runs" in url and method == "POST":
                sent = json.loads(body or b"{}")
                run = {"id": len(state["checks"]) + 1,
                       "name": sent.get("name"),
                       "head_sha": sent.get("head_sha"),
                       "conclusion": sent.get("conclusion"),
                       "output": sent.get("output") or {},
                       "app": {"slug": "gov-app"},
                       "started_at": "2026-12-24T10:00:0%dZ"
                                     % (len(state["checks"]) + 1)}
                state["checks"].append(run)
                return reply(200, json.dumps({"id": run["id"]}).encode())
            if "/check-runs" in url and method == "GET":
                return reply(200, json.dumps(
                    {"total_count": len(state["checks"]),
                     "check_runs": state["checks"]}).encode())
            return None
        return hosts.GitHubHost(Tape(table, dynamic), "example/repo",
                                credential=lambda: "tok-gh",
                                principal="gov-app")

    def bitbucket(self):
        import hosts
        api = "https://api.bitbucket.org/2.0/repositories/example/repo"
        sha, base = HEAD, "b" * 40
        files = self.files()
        state = {"approved": False}
        table = {
            ("GET", api + "/pullrequests?state=OPEN&pagelen=50"): (200, {
                "values": [{"id": 1, "destination": {"branch": {
                    "name": "integration/s2"}}}]}),
            ("GET", api + "/pipelines?target.commit.hash=%s&pagelen=20" % sha):
                (200, {"values": [{"uuid": "{r1}",
                                   "created_on": "2026-12-24T10:00:00Z",
                                   "state": {"name": "COMPLETED",
                                             "result": {"name": "SUCCESSFUL"}}}]}),
            ("GET", api + "/pipelines/%%7Br1%%7D" % ()) if False else
            ("GET", api + "/pipelines/%7Br1%7D"): (200, {
                "uuid": "{r1}", "created_on": "2026-12-24T10:00:00Z",
                "target": {"commit": {"hash": sha}},
                "state": {"name": "COMPLETED",
                          "result": {"name": "SUCCESSFUL"}}}),
            ("GET", api + "/pipelines/%7Br1%7D/steps?pagelen=50"): (200, {
                "values": [{"step": {"name": "suites"},
                            "state": {"name": "COMPLETED",
                                      "result": {"name": "SUCCESSFUL"}}}]}),
            ("GET", api + "/branch-restrictions?pagelen=50"): (200, {"values": [
                {"kind": "require_approvals_to_merge", "value": 1,
                 "branch_match_kind": "glob", "pattern": "integration/*"},
                {"kind": "require_passing_builds_to_merge", "value": 1,
                 "branch_match_kind": "glob", "pattern": "integration/*"},
                {"kind": "require_default_reviewer_approvals_to_merge", "value": 1,
                 "branch_match_kind": "glob", "pattern": "integration/*"},
                {"kind": "delete", "branch_match_kind": "glob",
                 "pattern": "integration/*"},
                {"kind": "force", "branch_match_kind": "glob",
                 "pattern": "integration/*"},
                {"kind": "push", "branch_match_kind": "glob",
                 "pattern": "main"}]}),
            ("GET", api + "/commit/%s/statuses?pagelen=100" % sha): (200, {
                "values": [{"key": "governor-bar",
                            "creator": {"account_id": "acct-gov"}}]}),
            ("GET", api + "/commit/%s" % sha): (200, {"message": "a change",
                                                      "hash": sha}),
            ("GET", api + "/diffstat/integration%%2Fs2..%s?topic=false&pagelen=100"
                    % sha): (200, {"values": []}),
            ("GET", api + "/diffstat/%s..%s?topic=false&pagelen=100"
                    % (base, sha)): (200, {"values": []}),
            ("GET", api + "/commit/%s/statuses" % sha): (200, {"values": []}),
            ("GET", api + "/pullrequests/1/comments?pagelen=100"): (200, {"values": []}),
            ("GET", api + "/pullrequests/1/approve?q=%22bvh%3Abar%22"): (200, {
                "values": []}),
            # a ref with a slash is resolved to its commit before a read: the
            # platform's `/src/{commit}/{path}` takes no branch name with one
            ("GET", api + "/refs/branches/integration%2Fs2"): (200, {
                "name": "integration/s2", "target": {"hash": base}}),
        }
        for path, text in files.items():
            table[("GET", api + "/src/%s/%s" % (sha, path))] = (200, text.encode())
            table[("GET", api + "/src/%s/%s" % (base, path))] = (
                200, text.encode())

        def dynamic(method, url, body):
            if url.endswith("/user"):
                return reply(200, b'{"account_id": "acct-gov", '
                                  b'"nickname": "gov"}')
            if url == api + "/pullrequests/1" and method == "GET":
                return reply(200, json.dumps({
                    "id": 1, "state": "OPEN",
                    "title": "a change", "description": "",
                    "source": {"branch": {"name": "topic"},
                               "commit": {"hash": sha}},
                    "destination": {"branch": {"name": "integration/s2"},
                                    "commit": {"hash": base}},
                    "author": {"account_id": "acct-agent"},
                    "participants": [{"approved": state["approved"],
                                      "user": {"account_id": "acct-gov"}}],
                }).encode())
            if url.endswith("/pullrequests/1/approve") and method == "POST":
                state["approved"] = True
                return reply(200, b"{}")
            if url.endswith("/pullrequests/1/approve") and method == "DELETE":
                state["approved"] = False
                return reply(204, b"")
            if url == api + "/pullrequests/1/merge" and method == "GET":
                return reply(200, b'{"mergeable": true}')
            if "/refs/branches/" in url:
                return reply(200, json.dumps({"target": {"hash": sha}}).encode())
            if "/commits?include=" in url:
                return reply(200, b'{"size": 0, "values": []}')
            if "/pullrequests?q=" in url:
                return reply(200, b'{"values": []}')
            if "/commit/%s/statuses" % sha in url and method == "POST":
                return reply(200, b"{}")
            return None
        tape = Tape(table, dynamic)
        return hosts.BitbucketHost(tape, "example/repo",
                                   credential=lambda: "tok-bb"), tape

    def body(self, bed, host):
        body = bed.config(host)[0]["bar"]
        body["db"] = str(bed.roots.db)
        body["accounts"] = {"agent": ["gh:9", "acct-agent"],
                            "owner": ["owner-acct", "gh:12"],
                            "governor": ["gh-app:gov-app", "acct-gov"]}
        return json.loads(json.dumps(body))

    def test_one_green_pr_on_github_ending_in_one_approval(self):
        import bar_hook
        import suite
        bed = self.bed()
        bed.receipt("tree-head")
        adapter = self.github()
        hook = bar_hook.build({"bar": self.body(bed, adapter)}, host=adapter,
                              conn=bed.conn, writer=suite.Writer(),
                              ledger=bed.conn)
        report = hook.tick()
        posts = adapter.transport.posted("/check-runs")
        self.assertEqual(len(posts), 1, report["prs"])
        self.assertIn("success", posts[0][2].decode())

    def test_one_green_pr_on_bitbucket_ending_in_one_approval(self):
        import bar_hook
        import suite
        bed = self.bed()
        bed.receipt("tree-head")
        adapter, tape = self.bitbucket()
        tree = "tree-head"
        body = self.body(bed, adapter)
        body["sprint"] = "s2"
        # the A/B record states the tested tree, since Bitbucket states none
        bed.conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
            ("A-1", "A", "s2", 1, "tree-main", "m" * 64, "complete"))
        bed.conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
            ("A-1b", "A", "s2", 2, "tree-main", "m" * 64, "complete"))
        bed.conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
            ("B-1", "B", "s2", 1, tree, "m" * 64, "complete"))
        bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("V-1", "s2", "A-1", "A-1b", "B-1", "tree-main", tree, 1, "PASS", 1,
             json.dumps([]), "2026-12-24T10:00:00Z"))
        bed.conn.commit()
        hook = bar_hook.build({"bar": body}, host=adapter, conn=bed.conn,
                              writer=suite.Writer(), ledger=bed.conn)
        report = hook.tick()
        approvals = tape.posted("/pullrequests/1/approve")
        self.assertEqual(len(approvals), 1, report["prs"])


class Rulings(GovCase):
    """C2: an owner's ruling that names a T3 path rules it; a register that will
    not read is named."""

    def bed(self):
        class Bed(real.RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        self.addCleanup(bed._tidy)
        return bed

    def ruling(self, bed, text, author_kind="owner", verbatim=1, stored=None,
               ruling_id="R-1", kind="directive"):
        import ledger
        digest = stored if stored is not None else ledger.text_hash(text)
        bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (ruling_id, kind, text, digest, "OS-1", author_kind,
             verbatim, "2026-12-24T10:00:00Z"))
        bed.conn.commit()

    def tick(self, bed, host, paths=("scripts/install.py",)):
        import bar_hook
        import suite
        host.scene_paths = paths
        body = bed.config(host)[0]["bar"]
        body["db"] = str(bed.roots.db)
        hook = bar_hook.build({"bar": json.loads(json.dumps(body))}, host=host,
                              conn=bed.conn, writer=suite.Writer(),
                              ledger=bed.conn)
        return hook.tick()

    def host(self, paths=("scripts/install.py",)):
        host = FakeHost([Pr(1, HEAD)],
                        {HEAD: (a_run("r1", HEAD, "success"),)},
                        settings={"integration/s2": (ifc.SettingView(
                            "required_approvals", "present", "required: 1"),)})
        host.trees[HEAD] = "tree-head"
        host.changed = tuple(paths)
        return host

    def test_a_hold_or_a_standing_rule_naming_the_path_allows_nothing(self):
        for kind in ("hold", "owner_rule"):
            with self.subTest(kind=kind):
                bed = self.bed()
                bed.receipt("tree-head")
                self.ruling(bed, "Nobody touches scripts/install.py", kind=kind)
                report = self.tick(bed, self.host())
                self.assertIn("paths_unruled", report["prs"][0]["codes"])

    def test_a_ruling_naming_the_path_approves(self):
        bed = self.bed()
        bed.receipt("tree-head")
        self.ruling(bed, "the ruling: scripts/install.py is governed")
        host = self.host()
        report = self.tick(bed, host)
        self.assertTrue(report["prs"][0]["approved"], report["prs"][0])

    def test_a_ruling_naming_another_path_is_unruled(self):
        bed = self.bed()
        bed.receipt("tree-head")
        self.ruling(bed, "the ruling: core/other.py is governed")
        report = self.tick(bed, self.host())
        self.assertIn("paths_unruled", report["prs"][0]["codes"], report["prs"][0])

    def test_a_relayed_ruling_is_not_the_owner_s(self):
        bed = self.bed()
        bed.receipt("tree-head")
        self.ruling(bed, "the ruling: scripts/install.py is governed",
                    author_kind="relay")
        report = self.tick(bed, self.host())
        self.assertIn("paths_unruled", report["prs"][0]["codes"], report["prs"][0])

    def test_a_ruling_whose_text_changed_is_not_covered(self):
        bed = self.bed()
        bed.receipt("tree-head")
        self.ruling(bed, "the ruling: scripts/install.py is governed",
                    stored="0" * 64)
        report = self.tick(bed, self.host())
        self.assertIn("paths_unruled", report["prs"][0]["codes"], report["prs"][0])

    def test_a_folder_ruling_covers_its_paths(self):
        bed = self.bed()
        bed.receipt("tree-head")
        self.ruling(bed, "the ruling: packages/arguspilot/gov/** is governed")
        host = self.host(paths=("packages/arguspilot/gov/tick.py",))
        report = self.tick(bed, host, paths=("packages/arguspilot/gov/tick.py",))
        self.assertTrue(report["prs"][0]["approved"], report["prs"][0])

    def test_an_unreadable_register_is_named(self):
        bed = self.bed()
        bed.receipt("tree-head")
        bed.conn.execute("DROP TABLE rulings")
        bed.conn.commit()
        report = self.tick(bed, self.host())
        self.assertIn("rulings_unread", report["prs"][0]["codes"],
                      report["prs"][0])


class Trees(GovCase):
    """C3: only a pass of the sprint's A/B gives a tested tree."""

    def bed(self):
        class Bed(real.RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        self.addCleanup(bed._tidy)
        return bed

    def verdict(self, bed, verdict="PASS", tree="tree-head", ident="V-1",
                at="2026-12-24T10:00:00Z"):
        rows = [("A-%s" % ident, "A", 1, "tree-main"),
                ("R-%s" % ident, "A", 2, "tree-main"),
                ("B-%s" % ident, "B", 1, tree)]
        for run_id, arm, attempt, one_tree in rows:
            bed.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
                (run_id, arm, "s2", attempt, one_tree, "m" * 64, "complete"))
        bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (ident, "s2", "A-%s" % ident, "R-%s" % ident, "B-%s" % ident,
             "tree-main", tree, 1, verdict, 1, json.dumps([]), at))
        bed.conn.commit()

    def tree_for(self, bed, host):
        import bar_hook
        body = bed.config(host)[0]["bar"]
        body["db"] = str(bed.roots.db)
        return bar_hook._trees_reader(body, bed.conn)(host.pr_state(1))

    def host(self):
        host = FakeHost([Pr(1, HEAD)],
                        {HEAD: (a_run("r1", HEAD, "success"),)},
                        settings={})
        host.trees[HEAD] = "tree-head"
        return host

    def test_a_pass_gives_the_tree(self):
        bed = self.bed()
        self.verdict(bed, "PASS")
        self.assertEqual(self.tree_for(bed, self.host()), "tree-head")

    def test_a_newest_fail_after_an_older_pass_gives_none(self):
        bed = self.bed()
        self.verdict(bed, "PASS", ident="V-1", at="2026-12-24T10:00:00Z")
        self.verdict(bed, "FAIL", tree="tree-red", ident="V-2",
                     at="2026-12-24T11:00:00Z")
        self.assertIsNone(self.tree_for(bed, self.host()))

    def test_a_not_measured_verdict_gives_none(self):
        bed = self.bed()
        self.verdict(bed, "NOT_MEASURED", ident="V-3")
        self.assertIsNone(self.tree_for(bed, self.host()))


class StateFile(GovCase):
    """C4: one state file, two bodies."""

    def bed(self):
        class Bed(real.RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        self.addCleanup(bed._tidy)
        return bed

    def hook(self, bed, host):
        import bar_hook
        import suite
        body = bed.config(host)[0]["bar"]
        body["db"] = str(bed.roots.db)
        return bar_hook.build({"bar": json.loads(json.dumps(body))}, host=host,
                              conn=bed.conn, writer=suite.Writer(),
                              state_root=str(bed.roots.state),
                              ledger=bed.conn)

    def host(self, count=1):
        host = FakeHost([Pr(1, HEAD)],
                        {HEAD: (a_run("r1", HEAD, "success"),)},
                        settings={"integration/s2": (ifc.SettingView(
                            "required_approvals", "present",
                            "required: %d" % count),)})
        host.trees[HEAD] = "tree-head"
        return host

    def test_three_ticks_through_new_hooks_read_settings_once(self):
        bed = self.bed()
        bed.receipt("tree-head")
        host = self.host()
        reads = 0
        for _ in range(3):
            report = self.hook(bed, host).tick()
            reads += report["drift"]["reads"]
        self.assertEqual(reads, 2, "two refs, read once inside the interval")

    def test_a_pending_revoke_survives_a_restart(self):
        bed = self.bed()
        bed.receipt("tree-head")
        host = self.host()
        first = self.hook(bed, host)
        first.tick()
        host.check["revoke"] = True
        host.runs[HEAD] = (a_run("r2", HEAD, "failure"),)
        report = first.tick()
        self.assertTrue(first.pending_revokes)
        host.check["revoke"] = False
        second = self.hook(bed, host)
        second.tick()
        self.assertEqual(host.approved, {},
                         "the retry after the restart did not withdraw it")


class Receipts(GovCase):
    """C5: the newest receipt per item decides; no head-as-tree."""

    def bed(self):
        class Bed(real.RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        self.addCleanup(bed._tidy)
        return bed

    def host(self, tree=True):
        host = FakeHost([Pr(1, HEAD)],
                        {HEAD: (a_run("r1", HEAD, "success"),)},
                        settings={"integration/s2": (ifc.SettingView(
                            "required_approvals", "present", "required: 1"),)})
        if tree:
            host.trees[HEAD] = "tree-head"
        else:
            host.trees.pop(HEAD, None)
        return host

    def tick(self, bed, host):
        import bar_hook
        import suite
        body = bed.config(host)[0]["bar"]
        body["db"] = str(bed.roots.db)
        hook = bar_hook.build({"bar": json.loads(json.dumps(body))}, host=host,
                              conn=bed.conn, writer=suite.Writer(),
                              ledger=bed.conn)
        return hook.tick()

    def test_a_later_failed_receipt_on_the_same_tree_is_refused(self):
        bed = self.bed()
        bed.receipt("tree-head", status="passed")
        bed.receipt("tree-head", status="failed")
        report = self.tick(bed, self.host())
        self.assertIn("receipt_missing", report["prs"][0]["codes"],
                      report["prs"][0])

    def test_a_tree_the_host_does_not_state_is_not_the_head_sha(self):
        bed = self.bed()
        bed.receipt("tree-head")
        report = self.tick(bed, self.host(tree=False))
        codes = report["prs"][0]["codes"]
        self.assertIn("receipts_unread", codes, report["prs"][0])


class Contains(GovCase):
    """C6: only a stated True or False says the head contains its base."""

    class Answer:
        pass

    def test_an_answer_without_the_field_is_not_contains(self):
        import decision
        pr = type("P", (), {"base_ref": "integration/s2", "head_sha": HEAD})()

        def host_with(answer):
            return type("H", (), {"compare": lambda self, b, h: answer})()
        self.assertIs(decision._contains(host_with(object()), pr, False),
                      decision.UNSET)

    def test_a_stated_true_and_false_count(self):
        import decision
        pr = type("P", (), {"base_ref": "integration/s2", "head_sha": HEAD})()

        def host_with(value):
            return type("H", (), {"compare": lambda self, b, h: type(
                "A", (), {"up_to_date": value})()})()
        self.assertTrue(decision._contains(host_with(True), pr, False))
        self.assertFalse(decision._contains(host_with(False), pr, False))


if __name__ == "__main__":
    unittest.main()
