#!/usr/bin/env python3
"""P1 (S5): the required-job inventory, the one read, and the two transports.

The transports run against recordings: a recorded transport refuses a request it
does not hold, so no test here can make a live call. What is proved is that the
bar's read is the same code on both families, that an unanswered field becomes a
named reason rather than a pass, and that a bearer never reaches an error.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import sys
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import importlib.util  # noqa: E402

import interfaces as ifc  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import suite  # noqa: E402
import evidence  # noqa: E402
import hosts  # noqa: E402
import inventory  # noqa: E402
import refusal  # noqa: E402

# The fake host is test code, loaded by path so it never joins `sys.path` and no
# product module could import it (TRK-2, core/tests/test_no_fake_import.py).
_spec = importlib.util.spec_from_file_location(
    "s5_fake_code_host", REPO_ROOT / "core" / "tests" / "fakes" / "fake_code_host.py")
fake_code_host = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_code_host)


def manifest(jobs=("suites", "registry", "scope")):
    return json.dumps({"schema": inventory.MANIFEST_SCHEMA,
                       "workflows": ["CI"]})


def prepush(python="3.10"):
    listed = [{"job": "CI", "name": "registry", "cost_s": 8,
               "command": ["python", "core/control_registry.py", "--check"]},
              {"job": "CI", "name": "scope", "cost_s": 2,
               "command": ["bash", "scripts/scope_gate.sh"]}]
    return json.dumps({"schema": inventory.SCHEMA, "python": python,
                       "workflows": {"CI": ["WF"]}, "jobs": listed})


def bodies(jobs=("suites", "registry", "scope")):
    return {"WF": suite.workflow_text("CI", jobs)}


class Seeded:
    """FakeCodeHost with the manifest on the base and one green run of the head."""

    def __init__(self):
        self.host = fake_code_host.FakeCodeHost()
        self.host.blobs[(fake_code_host.BASE_SHA,
                         inventory.PATH)] = manifest().encode("utf-8")
        self.host.blobs[(fake_code_host.BASE_SHA,
                         inventory.PREPUSH_PATH)] = prepush().encode("utf-8")
        for path, text in bodies().items():
            self.host.blobs[(fake_code_host.BASE_SHA, path)] = text.encode("utf-8")
        self.host.runs = {
            "run-b": ifc.RunView("run-b", fake_code_host.HEAD_SHA, "success",
                                 jobs=("suites:success", "registry:success"),
                                 started_at="2026-12-24T11:00:00Z"),
            "run-a": ifc.RunView("run-a", fake_code_host.HEAD_SHA, "failure",
                                 jobs=("suites:failure",),
                                 started_at="2026-12-24T10:00:00Z"),
        }
        self.host.refs["topic"] = fake_code_host.HEAD_SHA
        self.number = self.host.open_pr("topic", fake_code_host.BASE_REF,
                                        "a change", "body", "bvh:test")


class InventoryRead(unittest.TestCase):
    def test_a_manifest_is_read_with_its_jobs_and_python(self):
        one = inventory.parse(manifest(), prepush(), source="base",
                              workflow_bodies=bodies())
        self.assertEqual(one.problems, (), [r.detail for r in one.problems])
        self.assertEqual(one.python, "3.10")
        self.assertEqual(one.names(), ("suites", "registry", "scope"))
        self.assertEqual([step.name for step in one.cheap()], ["scope", "registry"])
        self.assertEqual(one.step("registry").cost_s, 8)

    def test_a_workflow_maps_to_its_job_ids_and_never_by_name(self):
        one = inventory.parse(manifest(), prepush(), source="base",
                              workflow_bodies=bodies(("suites", "pinned")))
        self.assertEqual(one.names(), ("suites", "pinned"))
        self.assertEqual(one.workflow("CI").jobs, ("suites", "pinned"))
        self.assertNotIn("CI", one.names(), "a workflow name is not a job")

    def test_a_workflow_with_no_file_is_refused_not_dropped(self):
        one = inventory.parse(manifest(), prepush(), source="base",
                              workflow_bodies={})
        self.assertEqual(one.names(), ())
        self.assertTrue(any("CI" in reason.subject for reason in one.problems),
                        [r.as_dict() for r in one.problems])

    def test_a_file_whose_name_does_not_match_is_refused(self):
        wrong = {"WF": suite.workflow_text("Another name", ("suites",))}
        one = inventory.parse(manifest(), prepush(), source="base",
                              workflow_bodies=wrong)
        self.assertEqual(one.names(), ())
        self.assertTrue(any("the file's name is" in reason.detail
                            for reason in one.problems))

    def test_a_prepush_entry_cannot_add_a_job(self):
        body = json.loads(prepush())
        body["jobs"] = [{"job": "A job of its own", "name": "x", "cost_s": 1}]
        one = inventory.parse(manifest(), json.dumps(body), source="base",
                              workflow_bodies=bodies())
        self.assertEqual(one.names(), ("suites", "registry", "scope"))
        self.assertTrue(any("never a job" in reason.detail
                            for reason in one.problems))

    def test_a_manifest_is_read_through_the_host_at_the_base(self):
        seeded = Seeded()
        one = inventory.read(seeded.host, fake_code_host.BASE_REF)
        self.assertIn("suites", one.names())
        self.assertIn("integration/s1", one.source)

    def test_the_pr_s_own_tree_cannot_drop_a_job_the_base_requires(self):
        seeded = Seeded()
        seeded.host.blobs[(fake_code_host.HEAD_SHA, inventory.PATH)] =             json.dumps({"schema": inventory.MANIFEST_SCHEMA,
                        "workflows": ["CI"]}).encode("utf-8")
        seeded.host.blobs[(fake_code_host.HEAD_SHA, "WF")] =             suite.workflow_text("CI", ("suites",)).encode("utf-8")
        seeded.host.runs = {"run-b": ifc.RunView(
            "run-b", fake_code_host.HEAD_SHA, "success",
            jobs=("suites:success",), started_at="2026-12-24T11:00:00Z")}
        one = inventory.read(seeded.host, fake_code_host.BASE_REF)
        self.assertIn("registry", one.names())
        read = evidence.read(seeded.host, 1)
        verdict = evaluator.evaluate(
            read, {"inventory": one, "agent_accounts": (),
                   "governor_accounts": ("governor",)})
        self.assertIn("job_missing", verdict.codes)

    def test_an_absent_manifest_is_missing_not_none_required(self):
        seeded = Seeded()
        seeded.host.blobs.pop((fake_code_host.BASE_SHA, inventory.PATH))
        with self.assertRaises(inventory.InventoryRefused) as caught:
            inventory.read(seeded.host, fake_code_host.BASE_REF)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        one = inventory.reasons(None)
        self.assertEqual([reason.code for reason in one], ["inventory_missing"])

    def test_an_empty_manifest_refuses(self):
        one = inventory.parse(json.dumps(
            {"schema": inventory.MANIFEST_SCHEMA, "workflows": []}),
            source="base")
        self.assertEqual([reason.code for reason in inventory.reasons(one)],
                         ["inventory_empty"])

    def test_a_bad_item_is_named_and_the_others_read(self):
        one = inventory.parse(
            manifest(),
            json.dumps({"schema": inventory.SCHEMA, "python": "3.10",
                        "workflows": {"CI": ["WF"]},
                        "jobs": [{"job": "CI", "name": "registry",
                                  "cost_s": True}], "surprise": 1}),
            source="base", workflow_bodies=bodies(("suites", "registry")))
        self.assertEqual(one.names(), ("suites", "registry"))
        codes = [reason.code for reason in one.problems]
        self.assertGreaterEqual(codes.count("inventory_item"), 1)
        self.assertGreaterEqual(codes.count("inventory_unreadable"), 1)
        self.assertTrue(all(reason.subject for reason in one.problems))

    def test_a_prepush_job_without_a_command_is_named(self):
        body = json.loads(prepush())
        body["jobs"] = [{"job": "CI", "name": "x", "cost_s": 1}]
        one = inventory.parse(manifest(), json.dumps(body), source="base",
                              workflow_bodies=bodies())
        self.assertTrue(any("states no command" in reason.detail
                            for reason in one.problems))

    def test_a_non_json_body_is_one_typed_refusal(self):
        one = inventory.parse(bytes([0xff, 0xfe]) + b" not text")
        self.assertEqual([reason.code for reason in one.problems],
                         ["inventory_unreadable"])

    def test_the_repository_s_own_files_name_the_workflows_jobs(self):
        # The real files at this tree: docs/ab/manifest.json's workflow names,
        # the workflow files' own `name:` and their job ids. The repository's CI
        # carries two jobs (`suites` and the end-to-end `smoke`), the pinned
        # check one: three names, and the inventory is what the files state.
        root = REPO_ROOT
        one = inventory.parse(
            (root / inventory.PATH).read_text(encoding="utf-8"),
            (root / inventory.PREPUSH_PATH).read_text(encoding="utf-8"),
            source="the tree",
            workflow_bodies={
                path: (root / path).read_text(encoding="utf-8")
                for path in (".github/workflows/ci.yml",
                             ".github/workflows/pinned-check.yml")})
        self.assertEqual(one.problems, (), [r.detail for r in one.problems])
        self.assertEqual(one.names(), ("suites", "smoke", "pinned"))
        self.assertEqual(one.workflow("Pinned check").jobs, ("pinned",))


class RealFiles(unittest.TestCase):
    """The lead's check: this repository's own files, a green head and a short one."""

    def bed(self, jobs):
        root = REPO_ROOT
        host = fake_code_host.FakeCodeHost()
        for path in (inventory.PATH, inventory.PREPUSH_PATH,
                     ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml"):
            host.blobs[(fake_code_host.BASE_SHA, path)] = (
                root / path).read_bytes()
        host.refs["topic"] = fake_code_host.HEAD_SHA
        number = host.open_pr("topic", fake_code_host.BASE_REF, "a change",
                              "body", "bvh:real")
        host.runs = {"run-b": ifc.RunView(
            "run-b", fake_code_host.HEAD_SHA, "success",
            jobs=tuple("%s:success" % one for one in jobs),
            started_at="2026-12-24T11:00:00Z")}
        host.settings[fake_code_host.BASE_REF]["required_approvals"] = (
            "present", "required: 1")
        return host, number

    def test_the_inventory_is_the_three_jobs_the_workflows_state(self):
        host, _number = self.bed(("suites", "smoke", "pinned"))
        one = inventory.read(host, fake_code_host.BASE_REF)
        self.assertEqual(one.names(), ("suites", "smoke", "pinned"))
        self.assertEqual(one.problems, ())
        self.assertEqual([step.name for step in one.cheap()][:2],
                         ["scope", "placement"])

    def test_a_green_head_meets_the_inventory_and_a_short_one_is_refused(self):
        host, number = self.bed(("suites", "smoke", "pinned"))
        good = evaluator.evaluate(
            evidence.read(host, number),
            {"inventory": inventory.read(host, fake_code_host.BASE_REF),
             "agent_accounts": ("agent-bot",),
             "governor_accounts": ("governor",), "accounts_given": True,
             "contains": True, "diff_paths": (), "receipts": (),
             "check_authors": {}, "rulings": (), "texts": ()})
        self.assertTrue(good.approved, good.text())
        short, number2 = self.bed(("suites", "smoke"))
        bad = evaluator.evaluate(
            evidence.read(short, number2),
            {"inventory": inventory.read(short, fake_code_host.BASE_REF),
             "agent_accounts": ("agent-bot",),
             "governor_accounts": ("governor",), "accounts_given": True,
             "contains": True, "diff_paths": (), "receipts": (),
             "check_authors": {}, "texts": (), "rulings": ()})
        self.assertFalse(bad.approved)
        self.assertEqual(bad.codes, ["job_missing"])
        self.assertEqual(bad.reasons[0].subject, "pinned")


class Evidence(unittest.TestCase):
    def test_the_latest_run_of_the_head_is_read(self):
        read = evidence.read(Seeded().host, 1)
        self.assertEqual(read.run.run_id, "run-b")
        self.assertEqual(read.run.status, "success")
        self.assertEqual(read.head, fake_code_host.HEAD_SHA)
        self.assertEqual(len(read.runs), 2)

    def test_two_runs_with_no_host_time_are_ambiguous(self):
        runs = (ifc.RunView("r1", "sha", "success", jobs=("a:success",)),
                ifc.RunView("r2", "sha", "success", jobs=("a:success",)))
        run, why, earlier = evidence.choose(runs)
        self.assertIsNone(run)
        self.assertEqual(why.code, "run_ambiguous")
        self.assertEqual(earlier, ())

    def test_an_earlier_red_run_comes_with_the_green_one(self):
        seeded = Seeded()
        read = evidence.read(seeded.host, 1)
        self.assertEqual(sorted(one.run_id for one in read.runs),
                         ["run-a", "run-b"])
        self.assertEqual(read.run.run_id, "run-b")

    def test_a_missing_run_is_named(self):
        seeded = Seeded()
        seeded.host.runs = {}
        read = evidence.read(seeded.host, 1)
        self.assertIsNone(read.run)
        self.assertIn("run_missing", [reason.code for reason in read.reasons])

    def test_a_run_of_another_head_is_named(self):
        seeded = Seeded()
        seeded.host.runs = {"run-x": ifc.RunView(
            "run-x", fake_code_host.HEAD_SHA, "success", jobs=("suites:success",),
            started_at="2026-12-24T10:00:00Z")}
        listed = fake_code_host.FakeCodeHost.read_run
        seeded.host.read_run = lambda run_id: ifc.RunView(
            run_id, fake_code_host.BASE_SHA, "success",
            jobs=("suites:success",), started_at="2026-12-24T10:00:00Z")
        read = evidence.read(seeded.host, 1)
        self.assertIn("run_other_head", [reason.code for reason in read.reasons])

    def test_the_rule_is_read_from_the_host(self):
        read = evidence.read(Seeded().host, 1)
        self.assertEqual(read.rule.state, "read")
        self.assertTrue(read.rule.settings)
        self.assertEqual(read.rule.ref, fake_code_host.BASE_REF)

    def test_an_unreadable_rule_is_named_and_the_rest_read(self):
        seeded = Seeded()

        class Blind(type(seeded.host)):
            pass

        host = seeded.host

        def unreadable(ref):
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)

        host.read_settings = unreadable
        read = evidence.read(host, 1)
        self.assertEqual(read.rule.state, "unknown")
        self.assertIn("rule_unread", [reason.code for reason in read.reasons])
        self.assertIsNotNone(read.run)

    def test_an_unreadable_pr_is_one_typed_refusal_not_a_traceback(self):
        read = evidence.read(Seeded().host, 99)
        self.assertIsNone(read.pr)
        self.assertEqual([reason.code for reason in read.reasons],
                         ["adapter_unknown"])


def reply(body, status=200, headers=()):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return hosts.Reply(status, raw, tuple(headers))


class Recording:
    """A transport that answers only what a recording holds; anything else refuses."""

    def __init__(self, table):
        self.table = dict(table)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, tuple(headers), body))
        if (method, url) not in self.table:
            raise hosts.TransportRefused(
                "no recording for %s %s: a test never makes a live call"
                % (method, url))
        answer = self.table[(method, url)]
        return answer() if callable(answer) else answer


def github_table(sha, base, token_header="Bearer invented-for-the-recording"):
    repo = "example/repo"
    root = "https://api.github.com/repos/%s" % repo
    table = {
        ("GET", "%s/pulls/7" % root): reply({
            "number": 7, "state": "open", "mergeable": True,
            "head": {"ref": "topic", "sha": sha},
            "base": {"ref": "integration/s1", "sha": base},
            "user": {"id": 13, "login": "agent-bot"},
            "merge_commit_sha": "merge-1"}),
        ("GET", "%s/pulls/7/reviews?per_page=100" % root): reply([
            {"state": "APPROVED", "commit_id": sha,
             "submitted_at": "2026-12-24T10:00:00Z",
             "user": {"id": 11, "login": "gov-bot"}},
            {"state": "COMMENTED", "commit_id": sha,
             "submitted_at": "2026-12-24T10:05:00Z",
             "user": {"id": 12, "login": "owner"}}]),
        ("GET", "%s/actions/runs?head_sha=%s&per_page=100" % (root, sha)): reply({
            "workflow_runs": [{"id": 55, "head_sha": sha, "conclusion": "success",
                               "run_started_at": "2026-12-24T10:00:00Z"}]}),
        ("GET", "%s/actions/runs/55" % root): reply({
            "id": 55, "head_sha": sha, "conclusion": "success",
            "run_started_at": "2026-12-24T10:00:00Z"}),
        ("GET", "%s/actions/runs/55/jobs?per_page=100" % root): reply({"jobs": [
            {"name": "suites", "conclusion": "success"},
            {"name": "docs", "conclusion": "skipped"}]}),
        ("GET", "%s/rules/branches/integration%%2Fs1?per_page=100" % root): reply([]),
        ("GET", "%s/branches/integration%%2Fs1/protection" % root): reply({
            "enforce_admins": False,
            "required_pull_request_reviews": {"required_approving_review_count": 1},
            "required_status_checks": {"strict": False,
                                       "contexts": ["governor-bar", "CI"]},
            "allow_force_pushes": {"enabled": False},
            "allow_deletions": {"enabled": False}}),
        ("GET", "%s/commits/%s" % (root, sha)): reply(
            {"commit": {"message": "a change"}}),
        ("GET", "%s/commits/%s" % (root, base)): reply(
            {"commit": {"message": "the base"}}),
        ("GET", "%s/issues/7/comments?per_page=100" % root): reply([
            {"id": 91, "user": {"login": "owner"},
             "created_at": "2026-12-24T09:00:00Z", "body": "a finding"}]),
        ("GET", "%s/git/commits/%s" % (root, sha)): reply({"tree": {"sha": "tree-head"}}),
        ("GET", "%s/git/commits/%s" % (root, base)): reply({"tree": {"sha": "tree-base"}}),
        ("GET", "%s/git/commits/merge-1" % root): reply({"tree": {"sha": "tree-head"}}),
        # the ref whose settings are read: a branch the platform states
        ("GET", "%s/git/ref/heads/integration%%2Fs1" % root): reply({
            "object": {"sha": base}}),
    }
    return table


class Transports(unittest.TestCase):
    def test_github_read_paths_over_a_recording(self):
        sha, base = "a" * 40, "b" * 40
        recording = Recording(github_table(sha, base))
        host = hosts.build("github", recording, "example/repo")
        read = evidence.read(host, 7)
        self.assertEqual(read.pr.head_sha, sha)
        self.assertEqual(read.pr.author_id, "gh:13")
        self.assertEqual(read.pr.approvals, ("gh:11",))
        self.assertEqual(read.run.run_id, "55")
        self.assertIn("suites:success", read.run.jobs)
        self.assertIn("docs:skipped", read.run.jobs)
        self.assertEqual(read.tree_of(sha), "tree-head")
        self.assertEqual(dict((one.name, one.state)
                              for one in read.rule.settings)["required_approvals"],
                         "present")
        self.assertEqual(read.rule.required_count(), 1)
        self.assertEqual(read.reasons, ())

    def test_a_429_is_rate_limited_and_a_404_is_unknown(self):
        recording = Recording({
            ("GET", "https://api.github.com/repos/example/repo/git/ref/heads/main"):
                reply({"message": "slow down"}, 429, (("Retry-After", "60"),))})
        host = hosts.build("github", recording, "example/repo")
        with self.assertRaises(hosts.RateLimited) as caught:
            host.read_head("main")
        self.assertEqual(caught.exception.retry_after, "60")

        bare = hosts.build("github", Recording({}), "example/repo")
        with self.assertRaises(hosts.TransportRefused) as missing:
            bare.read_head("main")
        self.assertIn("no recording", str(missing.exception))

        empty = hosts.build("github", Recording({}), "example/repo")
        empty.transport = Recording({(
            "GET", "https://api.github.com/repos/example/repo/git/ref/heads/main"):
            reply({"message": "not found"}, 404)})
        with self.assertRaises(ifc.InterfaceRefused) as gone:
            empty.read_head("main")
        self.assertEqual(gone.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_bitbucket_read_paths_over_a_recording(self):
        sha, base = "c" * 40, "d" * 40
        api = "https://api.bitbucket.org/2.0/repositories/example/repo"
        table = {
            ("GET", "%s/pullrequests/7" % api): reply({
                "id": 7, "state": "OPEN",
                "source": {"branch": {"name": "topic"},
                           "commit": {"hash": sha}},
                "destination": {"branch": {"name": "integration/s1"},
                                "commit": {"hash": base}},
                "author": {"nickname": "agent-bot"},
                "participants": [{"approved": True, "user": {"nickname": "gov-bot"}},
                                 {"approved": False, "user": {"nickname": "owner"}}]}),
            ("GET", "%s/pullrequests/7/merge" % api): reply({"mergeable": True}),
            ("GET", "%s/pullrequests/7/comments?pagelen=100" % api): reply({"values": [
                {"id": 91, "user": {"nickname": "owner"},
                 "created_on": "2026-12-24T09:00:00Z",
                 "content": {"raw": "a finding"}}]}),
            ("GET", "%s/pipelines?target.commit.hash=%s&pagelen=20" % (api, sha)): reply({
                "values": [{"uuid": "{run-9}", "state": {"name": "COMPLETED"},
                            "created_on": "2026-12-24T10:00:00Z"}]}),
            ("GET", "%s/pipelines/%%7Brun-9%%7D" % api): reply({
                "uuid": "{run-9}", "state": {"name": "COMPLETED"},
                "target": {"commit": {"hash": sha}},
                "created_on": "2026-12-24T10:00:00Z"}),
            ("GET", "%s/pipelines/%%7Brun-9%%7D/steps?pagelen=50" % api): reply({
                "values": [{"step": {"name": "suites"},
                            "state": {"result": {"name": "SUCCESSFUL"}}}]}),
            ("GET", "%s/src/%s/?pagelen=100&max_depth=100" % (api, sha)): reply({
                "values": [{"type": "commit_file", "path": "a.py", "size": 10},
                           {"type": "commit_directory", "path": "docs"}]}),
            ("GET", "%s/src/%s/?pagelen=100&max_depth=100" % (api, base)): reply({
                "values": [{"type": "commit_file", "path": "a.py", "size": 9}]}),
            ("GET", "%s/branch-restrictions?pagelen=50" % api): reply({"values": [
                {"kind": "push", "branches": [{"name": "main,integration/s1"}]},
                {"kind": "require_approvals_to_merge",
                 "users": [{"nickname": "owner"}], "branches": [{"name": "main"}]},
                {"kind": "require_passing_builds_to_merge",
                 "branches": [{"name": "integration/s1"}]}]}),
            ("GET", "%s/refs/branches/integration%%2Fs1" % api): reply({
                "target": {"hash": base}}),
        }
        recording = Recording(table)
        host = hosts.build("bitbucket", recording, "example/repo")
        read = evidence.read(host, 7)
        self.assertEqual(read.pr.head_sha, sha)
        self.assertEqual(read.pr.approvals, ("gov-bot",))
        self.assertIn("suites:success", read.run.jobs)
        states = dict((one.name, one.state) for one in read.rule.settings)
        # the platform states no default-reviewer rule here: the governor has no
        # approval of its own on Bitbucket, which is an absence, not "unknown"
        # the recording answers no default reviewers and the host has no
        # principal: who may approve is not readable, which is "unknown"
        self.assertEqual(states["governor_approval"], "absent")
        self.assertEqual(states["no_direct_push"], "present")

    def test_the_same_code_runs_on_either_transport(self):
        sha, base = "e" * 40, "f" * 40
        one = evidence.read(hosts.build("github", Recording(github_table(sha, base)),
                                        "example/repo"), 7)
        self.assertEqual(one.head, sha)
        self.assertEqual(one.run.sha, sha)
        self.assertEqual([job.split(":")[0] for job in one.run.jobs],
                         ["suites", "docs"])

    def test_no_bearer_reaches_an_error(self):
        token = "tok-gh-secret-9999"
        recording = Recording({})
        host = hosts.build("github", recording, "example/repo",
                           credential=lambda: token)
        with self.assertRaises(hosts.TransportRefused) as caught:
            host.read_head("main")
        self.assertNotIn(token, str(caught.exception))
        for _method, _url, headers, _body in recording.calls:
            for name, value in headers:
                if name.lower() == "authorization":
                    self.assertEqual(value, "Bearer %s" % token)
        host2 = hosts.build("github", Recording({
            ("GET", "https://api.github.com/repos/example/repo/git/ref/heads/main"):
                reply({"message": "denied"}, 403)}), "example/repo",
            credential=lambda: token)
        with self.assertRaises(ifc.InterfaceRefused) as refused:
            host2.read_head("main")
        self.assertNotIn(token, str(refused.exception))
        self.assertEqual(refused.exception.code, ifc.ADAPTER_REFUSED)

    def test_no_credential_is_a_refusal_not_an_anonymous_call(self):
        recording = Recording({})
        host = hosts.build("github", recording, "example/repo",
                           credential=lambda: "")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.read_head("main")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertEqual(recording.calls, [])

    def test_bitbucket_answers_the_tree_question_by_its_diffstat(self):
        api = "https://api.bitbucket.org/2.0/repositories/example/repo"
        one, two = "1" * 40, "2" * 40
        base = ("GET", "%s/diffstat/%s..%s?topic=false&pagelen=100"
                % (api, one, two))

        equal = hosts.build("bitbucket", Recording({base: reply(
            {"values": [], "pagelen": 100})}), "example/repo")
        self.assertTrue(equal.same_tree(one, two).same)

        different = hosts.build("bitbucket", Recording({base: reply(
            {"values": [{"status": "modified", "old": {"path": "a.py"},
                         "new": {"path": "a.py", "size": 10}}]})}),
            "example/repo")
        answer = different.same_tree(one, two)
        self.assertFalse(answer.same)
        self.assertIn("change", answer.why)

        same_size = hosts.build("bitbucket", Recording({base: reply(
            {"values": [{"status": "modified", "old": {"path": "b.py"},
                         "new": {"path": "b.py", "size": 7}}]})}),
            "example/repo")
        self.assertFalse(same_size.same_tree(one, two).same)

        missing = hosts.build("bitbucket", Recording({base: reply(
            {"message": "gone"}, 404)}), "example/repo")
        answer = missing.same_tree(one, two)
        self.assertIsNone(answer.same)
        self.assertFalse(answer.known)

        second = "/2.0/repositories/example/repo/diffstat/%s..%s?page=2" % (
            one, two)
        paged = hosts.build("bitbucket", Recording({
            base: reply({"values": [], "next": second}),
            ("GET", "https://api.bitbucket.org" + second): reply(
                {"values": [{"status": "added", "new": {"path": "c.py"}}]})}),
            "example/repo")
        self.assertFalse(paged.same_tree(one, two).same)

        cut = hosts.build("bitbucket", Recording({base: reply(
            {"values": [], "next": second})}), "example/repo")
        self.assertIsNone(cut.same_tree(one, two).same,
                          "a page not read to its end is not an answer")

    def test_bitbucket_states_no_tree_and_says_so(self):
        host = hosts.build("bitbucket", Recording({}), "example/repo")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.tree_of("1" * 40)
        self.assertEqual(caught.exception.code, ifc.NOT_IMPLEMENTED)

    def test_an_unknown_family_refuses_by_name(self):
        with self.assertRaises(hosts.TransportRefused) as caught:
            hosts.build("svn", Recording({}), "example/repo")
        self.assertIn("svn", str(caught.exception))


class Vocabulary(unittest.TestCase):
    def test_an_unknown_reason_code_raises(self):
        with self.assertRaises(ValueError):
            refusal.make("looks_green")

    def test_one_code_has_one_sentence_and_a_kind(self):
        seen = {}
        for code in refusal.CODES:
            kind, sentence = refusal.MEANINGS[code]
            self.assertIn(kind, refusal.KINDS)
            self.assertNotIn(sentence, seen, "%s repeats %s" % (code, seen.get(sentence)))
            seen[sentence] = code

    def test_the_log_keeps_order_and_drops_an_exact_repeat(self):
        log = refusal.ReasonLog()
        log.add("run_missing", "head", "none")
        log.add("job_missing", "suites", "")
        log.add("run_missing", "head", "none")
        self.assertEqual(log.codes(), ["run_missing", "job_missing"])


if __name__ == "__main__":
    unittest.main()
