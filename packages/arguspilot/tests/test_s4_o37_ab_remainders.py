#!/usr/bin/env python3
"""S4-O37 (F-22): Part AB's blocking findings, AB-1..AB-4, at shipped paths.

  * `AB1Keys` -- `pr_merge` and `push` keys reach the code host and are adopted,
    and a merged pull request is still the `pr_open` that was written;
  * `AB2Host` -- a foreign account's pull request and two pull requests under
    one key are refused;
  * `AB3Profiles` -- a profile the requested adapter does not use is not
    resolved;
  * `AB4Field` -- a tracker field overwritten after our note is not adopted.

Every node runs the shipped `ops.adopt` (the command's own function) or the
shipped `RemoteWriter.adopt` over the shipped hosts; the tracker nodes run the
real `JiraTrackerAdapter` over its file scene.

Run: python -m unittest test_s4_o37_ab_remainders -v
"""
import hashlib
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

for _path in (str(REPO_ROOT / "core"), str(REPO_ROOT / "core" / "tests"),
              str(PKG), str(PKG / "gov"), str(PKG / "bar"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import kimi_fixtures  # noqa: E402
import ops  # noqa: E402
import platform_double  # noqa: E402
import state_schema  # noqa: E402

REPO = platform_double.REPO
TICKET = adapter_doubles.TICKET
SCENE_TICKET = kimi_fixtures.TICKET
NOW = "2030-01-01T00:00:00Z"


def sha_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def sha_text(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def code_credential():
    """The factory a kimi-code config names for the bearer: invented text."""
    return lambda: "an-invented-bearer"


BITBUCKET_STATE = {}


def bitbucket_transport():
    """The factory a kimi-code config names: the recorded Bitbucket platform.

    A merged test states the row's state in the key search, as the platform
    does; the bare double's q answer carries no state field.
    """
    state = BITBUCKET_STATE["state"]
    inner = platform_double.bitbucket(state)
    if not BITBUCKET_STATE.get("merged"):
        return inner

    def call(method, url, headers, payload):
        answer = inner(method, url, headers, payload)
        if method == "GET" and "/pullrequests?q=" in url \
                and int(getattr(answer, "status", 0)) == 200:
            body = json.loads(answer.body.decode("utf-8"))
            for row in body.get("values") or ():
                row["state"] = "MERGED"
            return platform_double.Answer(
                200, json.dumps(body).encode("utf-8"))
        return answer

    return call


SCENE = {}


def scene_transport():
    """The factory a kimi-code config names: the file scene, its own account."""
    class AccountScene(kimi_fixtures.FileScene):
        def myself(self):
            return {"accountId": str(self.scene.get("bot") or "gov-bot")}

    return AccountScene(os.environ["KIMI_FIXTURES_SCENE"])


class World(unittest.TestCase):
    """One store, one recorded platform, the shipped command's `adopt`."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s4-o37-ab-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.db = self.state / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        conn.close()

    def platform(self):
        state = platform_double.platform()
        state.branches["feature/pr-1"] = platform_double.HEAD_SHA
        state.branches["feature/pr-2"] = platform_double.HEAD_SHA
        return state

    def save_platform(self, state):
        path = self.tmp / "platform.json"
        platform_double.save(state, path)
        return path

    def fake_config(self, platform, targets=True):
        body = {"adapters": "fake", "fake_code_host": str(platform)}
        if targets:
            body["targets"] = [{"repo": REPO}]
        path = self.tmp / "config.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def adopt(self, config, key, ticket):
        return ops.adopt(self.state, config_path=str(config), key=key,
                         ticket=ticket, actor="owner",
                         reason="the restore forgot this object",
                         db_path=self.db, now=NOW)

    def refused(self, config, key, ticket):
        try:
            self.adopt(config, key, ticket)
        except ops.OpsRefused as exc:
            return exc
        self.fail("the adoption was not refused")

    def intents(self):
        conn = state_schema.open_control(self.db, create=False)
        try:
            return [(row["key"], row["state"], row["kind"]) for row in
                    conn.execute("SELECT key, state, kind FROM "
                                 "remote_write_intents ORDER BY key")]
        finally:
            conn.close()

    def add_pr(self, state, head, body, author=None):
        number = state.add_pr(head, platform_double.BASE_BRANCH,
                              "a pull request", body)
        if author is not None:
            state.prs[number]["author"] = author
        return number


class AB1Keys(World):
    """AB-1: merge and push keys are adopted; a merged PR is the PR opened."""

    def test_a_merge_key_is_adopted_as_the_merge_that_landed(self):
        state = self.platform()
        number = self.add_pr(state, "feature/pr-1", "the drill\nbvh:merge:1")
        state.merge_now(number)
        config = self.fake_config(self.save_platform(state))
        answer = self.adopt(config, "bvh:merge:1", str(number))
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "pr_merge", answer)
        self.assertEqual(self.intents(), [("bvh:merge:1", "CONFIRMED",
                                           "pr_merge")])

    def test_a_push_key_is_adopted_as_the_branch_it_names(self):
        state = self.platform()
        config = self.fake_config(self.save_platform(state))
        answer = self.adopt(config, "bvh:push:feature/pr-1", "feature/pr-1")
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "push", answer)
        self.assertEqual(answer["remote_id"], "feature/pr-1", answer)
        self.assertEqual(self.intents(), [("bvh:push:feature/pr-1",
                                           "CONFIRMED", "push")])

    def test_a_merged_pull_request_is_still_the_pr_open_that_was_written(self):
        state = self.platform()
        number = self.add_pr(state, "feature/pr-1",
                             "the drill\nbvh:pr-open:bb-merged")
        state.merge_now(number)
        BITBUCKET_STATE["state"] = state
        BITBUCKET_STATE["merged"] = True
        project = json.loads(json.dumps(kimi_fixtures.PROJECT))
        project["code"]["host"] = "bitbucket"
        project["code"]["repo"] = REPO
        block = {"family": "kimi-code", "project": project,
                 "project_sha256": sha_text(json.dumps(project, sort_keys=True)),
                 "code_transport": __name__ + ":bitbucket_transport",
                 "code_credential": __name__ + ":code_credential"}
        path = self.tmp / "bitbucket.json"
        path.write_text(json.dumps({"adapters": block,
                                    "targets": [{"repo": REPO}]}),
                        encoding="utf-8")
        answer = self.adopt(path, "bvh:pr-open:bb-merged", str(number))
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "pr_open", answer)


class AB2Host(World):
    """AB-2: only our own account's pull request is taken in, and only one."""

    def test_a_foreign_accounts_pull_request_is_refused(self):
        state = self.platform()
        number = self.add_pr(state, "feature/pr-1",
                             "planted\nbvh:pr-open:victim01",
                             author={"id": 99, "login": "evil-external-user"})
        config = self.fake_config(self.save_platform(state))
        refused = self.refused(config, "bvh:pr-open:victim01", str(number))
        self.assertEqual(refused.code, ifc.POLICY_REFUSED, refused.detail)
        self.assertIn("gh:99", refused.detail)
        self.assertIn("only our own account", refused.detail)
        self.assertEqual(self.intents(), [])

    def test_two_pull_requests_under_one_key_are_refused(self):
        state = self.platform()
        first = self.add_pr(state, "feature/pr-1", "one\nbvh:pr-open:dup01")
        self.add_pr(state, "feature/pr-2", "two\nbvh:pr-open:dup01")
        config = self.fake_config(self.save_platform(state))
        refused = self.refused(config, "bvh:pr-open:dup01", str(first))
        self.assertEqual(refused.code, ifc.DUPLICATE_EVENT, refused.detail)
        self.assertEqual(self.intents(), [])


class SceneWorld(World):
    """One temporary store and the real tracker over a file scene."""

    def setUp(self):
        super().setUp()
        self.saved = {name: os.environ.get(name)
                      for name in ("KIMI_FIXTURES_SCENE", "ARGUS_SELFTEST")}
        self.saved_prefix = sys.pycache_prefix
        os.environ["ARGUS_SELFTEST"] = jira_adapter.selftest_token()
        sys.pycache_prefix = None
        self.addCleanup(self._tidy)
        self.project = kimi_fixtures.project_file(self.tmp)
        self.scene_path = self.tmp / "scene.json"
        os.environ["KIMI_FIXTURES_SCENE"] = str(self.scene_path)
        self.write_scene(kimi_fixtures.scene())

    def _tidy(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        sys.pycache_prefix = self.saved_prefix

    def write_scene(self, body):
        self.scene_path.write_text(json.dumps(body, indent=1), encoding="utf-8")

    def config(self, extra=None):
        block = {"family": "kimi-code", "project": self.project,
                 "project_sha256": sha_bytes(Path(self.project).read_bytes()),
                 "tracker_transport": __name__ + ":scene_transport"}
        if extra:
            block.update(extra)
        body = {"db": str(self.db), "state": str(self.state),
                "adapters": block, "targets": [{"repo": REPO}]}
        path = self.tmp / "config.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path


class AB3Profiles(SceneWorld):
    """AB-3: a profile the requested adapter does not use is not resolved."""

    def test_an_unrequested_broken_profile_does_not_block_the_tracker(self):
        key = "bvh:page:offline-prof:1"
        body = kimi_fixtures.scene()
        body["tickets"][SCENE_TICKET]["comments"] = [
            {"id": "1000", "author": {"accountId": "gov-bot"},
             "created": "2026-12-20T10:00:00",
             "body": jira_adapter._body_with_key(
                 jira_adapter.comment_body(SCENE_TICKET, "a page of ours"),
                 key)}]
        self.write_scene(body)
        config = self.config({"credential_profiles": {
            "code host down": [sys.executable, "-c",
                               "import sys; sys.exit(1)"]}})
        answer = self.adopt(config, key, SCENE_TICKET)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "page", answer)


class AB4Field(SceneWorld):
    """AB-4: a field overwritten after our note is not our write."""

    def key(self):
        return "bvh:field:%s:abcdef123456" % SCENE_TICKET

    def scene_with(self, value):
        body = kimi_fixtures.scene()
        body["tickets"][SCENE_TICKET]["fields"] = {"assignment": value}
        body["tickets"][SCENE_TICKET]["comments"] = [
            {"id": "2000", "author": {"accountId": "gov-bot"},
             "created": "2026-12-20T10:00:00",
             "body": jira_adapter._body_with_key(
                 jira_adapter.field_note(SCENE_TICKET, "assignment", "lane-a"),
                 self.key())}]
        return body

    def test_an_overwritten_field_is_refused(self):
        self.write_scene(self.scene_with("evil-lane"))
        refused = self.refused(self.config(), self.key(), SCENE_TICKET)
        self.assertEqual(refused.code, ifc.ADAPTER_UNKNOWN, refused.detail)
        self.assertEqual(self.intents(), [])

    def test_the_field_still_ours_is_adopted(self):
        self.write_scene(self.scene_with("lane-a"))
        answer = self.adopt(self.config(), self.key(), SCENE_TICKET)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "field_write", answer)


if __name__ == "__main__":
    unittest.main()
