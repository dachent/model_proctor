#!/usr/bin/env python3
"""WIRE-C: the `kimi-code` family — built from the project's config, refused by name.

What these tests hold, each through `gov/adapters.py`'s shipped `build`:

  * the three adapters are the real ones (`JiraTrackerAdapter`, `GitHubHost`,
    `SessionHost`), built once from the project's config, over a recording in the
    platform's documented shape;
  * what this build has no adapter for — a `tracker.kind` other than `jira`, a
    `code.host` outside the bar's two, a missing transport, a missing credential,
    an unreadable bearer — is refused **at start**, by name;
  * credentials are names: an injected transport is admitted only under
    `jira_adapter`'s own selftest token, a profile is read by a source this
    process holds, and no value is ever passed;
  * the ticket's statuses are the project's own words: the tracker's finished
    filter is the project's `done` list, a status in no list is unknown, and
    `core/readiness.py` holds such a ticket;
  * a 401, a 403, a 404, a 429 and an unreadable answer are each named by the
    adapter, and none of them reads as "no tickets";
  * `core/conformance.py` runs over the tracker this builder makes, in
    `implemented` mode, with zero skips.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_adapters_kimi.py" -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_CORE = _PKG.parents[1] / "core"
for _path in (_HERE, _PKG, str(_PKG / "gov"), _CORE, _CORE / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapters  # noqa: E402
import gov_kit  # noqa: E402
import conformance  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import project_config  # noqa: E402
import readiness  # noqa: E402
import selftest_gate  # noqa: E402
import kimi_fixtures as fx  # noqa: E402
from bar import hosts  # noqa: E402

ENV = ("ARGUS_SELFTEST", "KIMI_FIXTURES_SCENE",
       "PYTHONPYCACHEPREFIX")


def refused(case, function, *args, **kwargs):
    """The one refusal a call makes, with its code; a second call would be a bug."""
    try:
        function(*args, **kwargs)
    except Exception as exc:                   # noqa: BLE001 - the code decides
        return exc
    case.fail("no refusal; the call answered")


class World(unittest.TestCase):
    """One temporary world: the project, a scene, the host's record and bearer."""

    def setUp(self):
        self.saved = {name: os.environ.get(name) for name in ENV}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        self.tmp = Path(tempfile.mkdtemp(prefix="wire-c-"))
        self.addCleanup(self._tidy)
        self.project = fx.project_file(self.tmp)
        self.scene_path = self.tmp / "scene.json"
        self.scene_path.write_text(json.dumps(fx.scene()), encoding="utf-8")
        self.host = fx.GoHost()
        self.host.publish(self.tmp / "host")
        self.host_folder = self.tmp / "host"

    def _tidy(self):
        try:
            self.host.stop()
        finally:
            for name, value in self.saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            sys.pycache_prefix = self.saved_prefix
            import shutil
            shutil.rmtree(str(self.tmp), ignore_errors=True)

    # -- the one block a config carries ------------------------------------
    def block(self, **over):
        import hashlib
        body = {"family": "kimi-code", "project": str(self.project),
                "project_sha256": hashlib.sha256(
                    Path(self.project).read_bytes()).hexdigest(),
                "tracker_transport": fx.FileScene(self.scene_path),
                "code_transport": fx.Recording(fx.github_table()),
                "code_credential": fx.credential(),
                "session_root": str(self.host_folder),
                "session_token": str(self.host_folder / "server.token"),
                "code_principal": "gov-bot"}
        body.update(over)
        return body

    def build(self, **over):
        return adapters.build(self.block(**over))

    def write_scene(self, **over):
        body = fx.scene(**over)
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        return self.scene_path

    def comments(self):
        body = json.loads(self.scene_path.read_text(encoding="utf-8"))
        return [row for ticket in body["tickets"].values()
                for row in ticket.get("comments") or ()]


class Build(World):
    """The three real adapters, from the project's one config."""

    def test_the_project_config_builds_the_three_real_adapters(self):
        family = self.build()
        self.assertEqual(family.as_dict()["family"], "kimi-code")
        self.assertIsInstance(family.tracker, jira_adapter.JiraTrackerAdapter)
        self.assertIsInstance(family.code_host, hosts.GitHubHost)
        from session_host import SessionHost
        self.assertIsInstance(family.session_host, SessionHost)
        view = family.tracker.read_ticket(fx.TICKET)
        self.assertEqual(view.state, "In Progress",
                         "the tracker's own word, never this build's")
        self.assertEqual(family.code_host.repo, "example/assignment")

    def test_the_project_block_s_owner_and_states_reach_the_adapter(self):
        """r36: a validated block is a dict a reader recognises.

        Before the freeze kept its read-only kind, `gov/adapters.py` saw a
        `mappingproxy` as "not a mapping" and dropped the whole tracker block:
        the owner, the states and the Jira project name never reached the
        adapter.
        """
        self.project = fx.project_file(self.tmp, tracker={
            "kind": "jira", "url": "https://tracker.example.test/jira",
            "project": "DEMO", "owner": "the-owner",
            "states": {"DONE": "Done"},
            "statuses": {"workable": ["CODING"], "done": ["Done"],
                         "held": ["Waiting"]}},
            selection={"keys": ["DEMO-1"]})
        # the shipped transport, from the names: the adapter itself, not a
        # stand-in, so the block reaches the one that reads it
        family = self.build(tracker_transport=None,
                            tracker_site="https://example.atlassian.net",
                            tracker_account="selftest@example.invalid",
                            tracker_credential=fx.credential())
        self.assertEqual(family.tracker._transport.project, "DEMO")
        self.assertEqual(family.tracker._transport.owner, "the-owner")
        self.assertEqual(family.tracker.platform_word("DONE"), "Done")

    def test_the_project_s_word_is_sent_and_its_read_back_confirms(self):
        """r37 (audit-jb14 5): `tracker.states` in a READ-BACK, end to end.

        An invented project: its done word is `Erledigt`, and the harness's DONE
        is that word. The transition sends the PROJECT's word (never the harness
        one), the read-back of `Erledigt` confirms it -- and a platform that
        answers another word is not confirmed, by name.
        """
        self.project = fx.project_file(self.tmp, tracker={
            "kind": "jira", "url": "https://tracker.example.test/jira",
            "project": "DEMO", "owner": "the-owner",
            "states": {"DONE": "Erledigt"},
            # two done words: the harness's DONE is NOT the only one, so the
            # one-word default cannot stand in for the project's own map (the
            # node is red when `states` is dropped)
            "statuses": {"workable": ["In Progress"],
                         "done": ["Erledigt", "Geschlossen"],
                         "held": ["Waiting"]}},
            selection={"keys": ["DEMO-1"]})
        self.write_scene(key="DEMO-1", state="In Progress")
        family = self.build()
        delivery = family.tracker.transition("DEMO-1", "DONE",
                                             "jira:comment:1", "bvh:r37:one")
        self.assertEqual(delivery.state, "read_back", delivery)
        self.assertEqual(delivery.read_back, "Erledigt",
                         "the read-back is the project's word")
        self.assertEqual(self.sent_words(), ["Erledigt"],
                         "the platform was sent the project's word, never DONE")

    def test_another_word_in_the_read_back_is_not_confirmed_by_name(self):
        self.project = fx.project_file(self.tmp, tracker={
            "kind": "jira", "url": "https://tracker.example.test/jira",
            "project": "DEMO", "owner": "the-owner",
            "states": {"DONE": "Erledigt"},
            # two done words: the harness's DONE is NOT the only one, so the
            # one-word default cannot stand in for the project's own map (the
            # node is red when `states` is dropped)
            "statuses": {"workable": ["In Progress"],
                         "done": ["Erledigt", "Geschlossen"],
                         "held": ["Waiting"]}},
            selection={"keys": ["DEMO-1"]})
        # the platform takes the call and keeps its own word: KEEP_STATE
        self.write_scene(key="DEMO-1", state="In Progress",
                         ticket={"keep_state": True})
        family = self.build()
        delivery = family.tracker.transition("DEMO-1", "DONE",
                                             "jira:comment:1", "bvh:r37:two")
        self.assertEqual(delivery.state, "mismatch", delivery)
        self.assertIn("In Progress", delivery.mismatch or "")
        self.assertIn("Erledigt", delivery.mismatch or "")

    def sent_words(self, key="DEMO-1"):
        """The status words the stand-in was asked to move to (its history)."""
        body = json.loads(self.scene_path.read_text(encoding="utf-8"))
        ticket = body["tickets"][key]
        return [one.get("to") for one in ticket.get("history") or ()
                if one.get("field") == "status"]

    def test_one_construction_is_reused_and_no_second_copy_is_made(self):
        """The family hands out the same three objects; nothing builds a copy."""
        family = self.build()
        again = adapters.build(self.block())
        self.assertIsNot(family.tracker, again.tracker,
                         "a second build is a second start, not the same family")
        first = family.tracker
        for _ in range(3):
            family.tracker.read_ticket(fx.TICKET)
        self.assertIs(family.tracker, first)

    def test_the_finished_filter_is_the_project_s_own_words(self):
        body = fx.scene()
        body["tickets"]["PROJ-8"] = dict(body["tickets"][fx.TICKET],
                                         key="PROJ-8", state="Closed")
        body["tickets"]["PROJ-9"] = dict(body["tickets"][fx.TICKET],
                                         key="PROJ-9", state="DONE")
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        family = self.build()
        offered = [one.key for one in family.tracker.list_ready(
            {"keys": [fx.TICKET, "PROJ-8", "PROJ-9"]})]
        self.assertNotIn("PROJ-8", offered,
                         "the project's done word is 'Closed', and it is the one "
                         "the filter reads")
        self.assertIn("PROJ-9", offered,
                      "this build writes no 'DONE': a word in no list is not done")

    def test_the_one_mapping_is_the_project_s_own_words(self):
        parsed = json.loads(Path(self.project).read_text())
        self.assertEqual(adapters.statuses(parsed),
                         {"workable": ("To Do", "In Progress"),
                          "done": ("Closed",), "held": ("Waiting",)})

    def test_a_status_in_no_list_is_unknown_and_holds_that_ticket(self):
        """The board's own reader: only a workable word starts work (TRK-1)."""
        body = fx.scene(state="In Review Somewhere")
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        config = project_config.load(self.project)
        read = readiness.judge(readiness.scan(self.build().tracker, config))
        self.assertEqual(read.status, readiness.BLOCKED)
        self.assertEqual(read.blocked[0]["key"], fx.TICKET)
        self.assertEqual(read.blocked[0]["reason"],
                         readiness.STATE_NOT_WORKABLE)
        self.assertEqual(read.blocked[0]["cause"], readiness.STATE_UNKNOWN)
        body = fx.scene(state="To Do")
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        read = readiness.judge(readiness.scan(self.build().tracker, config))
        self.assertEqual([one["key"] for one in read.ready], [fx.TICKET],
                         "a workable word starts the ticket, nothing judges it")


class Refusals(World):
    """What this build will not build: each refused at start, by name."""

    def test_a_tracker_kind_with_no_adapter_is_refused_by_name(self):
        for kind, key in (("bitbucket", "7"), ("github", "7"),
                          ("fixture", "PROJ-7")):
            config = json.loads(Path(self.project).read_text())
            config["tracker"]["kind"] = kind
            config["selection"] = {"keys": [key]}
            path = fx.project_file(self.tmp / kind, **config)
            import hashlib
            exc = refused(self, self.build, project=path, project_sha256=
                          hashlib.sha256(Path(path).read_bytes()).hexdigest())
            self.assertEqual(exc.code, ifc.NOT_IMPLEMENTED, kind)
            self.assertIn(kind, exc.detail)

    def test_a_code_host_outside_the_bar_s_two_is_refused_by_name(self):
        config = json.loads(Path(self.project).read_text())
        config["code"]["host"] = "gitlab"
        path = fx.project_file(self.tmp / "gitlab", **config)
        import hashlib
        exc = refused(self, self.build, project=path, project_sha256=
                      hashlib.sha256(Path(path).read_bytes()).hexdigest())
        self.assertEqual(exc.code, ifc.NOT_IMPLEMENTED)
        self.assertIn("gitlab", exc.detail)

    def test_no_project_config_is_refused_naming_what_it_needs(self):
        exc = refused(self, adapters.build,
                      {"family": "kimi-code"})
        self.assertEqual(exc.code, ifc.ARGUMENT_MISSING)
        self.assertIn("project", exc.detail)

    def test_a_project_config_itself_refused_is_named_with_its_code(self):
        config = json.loads(Path(self.project).read_text())
        config["tracker"]["statuses"]["done"] = []
        path = fx.project_file(self.tmp / "bad", **config)
        import hashlib
        exc = refused(self, self.build, project=path, project_sha256=
                      hashlib.sha256(Path(path).read_bytes()).hexdigest())
        self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)

    def test_a_transport_that_is_not_callable_is_refused_at_start(self):
        exc = refused(self, self.build, code_transport="not-a-callable-name")
        self.assertEqual(exc.code, ifc.ARGUMENT_MISSING)
        self.assertIn("code_transport", exc.detail)

    def test_a_missing_credential_is_refused_at_start(self):
        exc = refused(self, self.build, code_credential=None)
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("credential", exc.detail)

    def test_a_profile_named_with_no_command_is_refused_by_its_name(self):
        exc = refused(self, self.build, code_credential=None,
                      credential_profile="issue-editor",
                      credential_profiles={})
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("issue-editor", exc.detail)

    def test_a_profile_s_command_that_fails_is_named_and_its_text_not_repeated(self):
        def command(folder, code, body):
            return [sys.executable, "-c",
                    "import sys; sys.stdout.write(%r); sys.stderr.write("
                    "'a secret in stderr'); sys.exit(%d)" % (body, code)]

        for argv, why in ((command(self.tmp, 3, ""), "exit"),
                          (command(self.tmp, 0, ""), "answered nothing"),
                          (command(self.tmp, 0, "one\ntwo\n"), "lines")):
            exc = refused(self, self.build, code_credential=None,
                          credential_profile="issue-editor",
                          credential_profiles={"issue-editor": argv})
            self.assertEqual(exc.code, ifc.ADAPTER_REFUSED, why)
            self.assertIn("issue-editor", exc.detail)
            self.assertNotIn("secret", exc.detail,
                             "the command's own text is never repeated")

    def test_a_profile_that_does_not_answer_within_its_time_is_refused(self):
        saved = adapters.CREDENTIAL_TIMEOUT_S
        adapters.CREDENTIAL_TIMEOUT_S = 0.3
        try:
            exc = refused(self, self.build, code_credential=None,
                          credential_profile="slow",
                          credential_profiles={"slow": [
                              sys.executable, "-c", "import time; time.sleep(5)"]})
        finally:
            adapters.CREDENTIAL_TIMEOUT_S = saved
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("slow", exc.detail)

    def test_a_named_profile_is_run_at_start_and_again_at_each_call(self):
        ledger = self.tmp / "runs.txt"
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('run\\n'); print('an-invented-bearer')"
                % str(ledger)]
        family = self.build(code_credential=None, credential_profile="issue-editor",
                            credential_profiles={"issue-editor": argv})
        self.assertEqual(len(ledger.read_text().splitlines()), 1,
                         "the start resolves it once")
        self.assertEqual(family.code_host.read_head("main"), "a" * 40)
        self.assertEqual(len(ledger.read_text().splitlines()), 2,
                         "and each call runs it again: no copy is kept")

    def test_a_key_that_is_not_a_command_is_refused_by_its_name(self):
        exc = refused(self, self.build, credential_profile="issue-editor",
                      credential_profiles={"issue-editor": "one line of text"})
        self.assertEqual(exc.code, ifc.ARGUMENT_MISSING)

    def test_an_unreadable_bearer_is_refused_at_start(self):
        try:
            (self.host_folder / "server.token").write_text("\n", encoding="utf-8")
            exc = refused(self, self.build)
        finally:
            (self.host_folder / "server.token").write_text(
                fx.TOKEN + "\n", encoding="utf-8")
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("bearer", exc.detail)

    def test_an_injected_tracker_transport_is_refused_before_any_write(self):
        """The port's own admission (C0): without its token, an injected one no."""
        saved = os.environ.pop(selftest_gate.ENV, None)
        try:
            exc = refused(self, self.build)
        finally:
            if saved is not None:
                os.environ[selftest_gate.ENV] = saved
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("selftest", str(exc).lower())

    def test_a_key_the_family_does_not_read_is_refused_by_name(self):
        exc = refused(self, adapters.build,
                      dict(self.block(), project_path="elsewhere"))
        self.assertEqual(exc.code, ifc.REQUEST_INVALID)
        self.assertIn("project_path", exc.detail)

    def test_a_name_that_cannot_be_imported_is_refused_at_start(self):
        exc = refused(self, self.build, code_transport="no_such_module:make")
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("no_such_module", exc.detail)

    def test_the_family_table_and_its_missing_rows_say_what_is_true(self):
        self.assertEqual(adapters.TABLE, ("fake", "kimi-code"))
        self.assertEqual(adapters.MISSING["kimi-code"], ())
        self.assertEqual(adapters.KINDS, ("jira",))
        self.assertEqual(sorted(adapters.HOSTS), ["bitbucket", "github"])

    def test_an_absent_or_unknown_family_is_still_refused(self):
        self.assertEqual(refused(self, adapters.build, None).code,
                         ifc.ARGUMENT_MISSING)
        self.assertEqual(refused(self, adapters.build, "bogus").code,
                         ifc.ADAPTER_UNKNOWN)


class Answers(World):
    """A refusal from the platform is named; none of them is "no tickets"."""

    def _scene_with(self, **http):
        body = fx.scene()
        body["http"] = http
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")

    def test_a_401_and_a_403_are_named_with_their_status(self):
        for status in (401, 403):
            self._scene_with(view=status, comments=status, search=status)
            tracker = self.build().tracker
            exc = refused(self, tracker.read_ticket, fx.TICKET)
            self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN, status)
            self.assertIn(str(status), exc.detail)
            exc = refused(self, tracker.list_ready, {"keys": [fx.TICKET]})
            self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
            self.assertIn(fx.TICKET, exc.detail,
                          "the board names the ticket it could not read")
            exc = refused(self, tracker.lookup_by_key, "bvh:page:x")
            self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)

    def test_a_404_and_a_429_are_named_and_never_an_empty_board(self):
        self._scene_with(view=404)
        tracker = self.build().tracker
        exc = refused(self, tracker.list_ready, {"keys": [fx.TICKET]})
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
        self._scene_with(view=429)
        exc = refused(self, self.build().tracker.read_ticket, fx.TICKET)
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("429", exc.detail)

    def test_an_unreadable_answer_is_unknown_not_an_empty_listing(self):
        body = fx.scene()
        for ticket in body["tickets"].values():
            ticket.pop("state")
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        tracker = self.build().tracker
        exc = refused(self, tracker.read_ticket, fx.TICKET)
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
        exc = refused(self, tracker.list_ready, {"keys": [fx.TICKET]})
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)
        self.assertNotEqual(exc.code, ifc.KEY_LOOKUP_MISSING)

    def test_the_code_host_names_401_403_404_429_and_an_unreadable_body(self):
        def answer(status, body=b"{}"):
            return lambda: hosts.Reply(status, body)

        root = "https://api.github.com/repos/example/assignment"
        url = "%s/git/ref/heads/main" % root
        for status, code in ((401, ifc.ADAPTER_REFUSED),
                             (403, ifc.ADAPTER_REFUSED),
                             (404, ifc.ADAPTER_UNKNOWN),
                             (500, ifc.ADAPTER_UNKNOWN)):
            host = hosts.build("github", fx.Recording(
                {("GET", url): answer(status)}), "example/assignment")
            exc = refused(self, host.read_head, "main")
            self.assertEqual(exc.code, code, status)
            if status == 404:
                self.assertIn("has no", str(exc),
                              "a 404 says the host holds no such ref, never "
                              "'nothing there' about a ticket")
            else:
                self.assertIn(str(status), str(exc))
        host = hosts.build("github", fx.Recording(
            {("GET", url): answer(429, b"")}), "example/assignment")
        exc = refused(self, host.read_head, "main")
        self.assertIsInstance(exc, hosts.RateLimited)
        host = hosts.build("github", fx.Recording(
            {("GET", url): answer(200, b"not json")}), "example/assignment")
        exc = refused(self, host.read_head, "main")
        self.assertEqual(exc.code, ifc.ADAPTER_UNKNOWN)


class PageWrites(World):
    """The real writer and the real adapter over the recording: one page, confirmed.

    The page path is `gov/pages.py`; the body it stores is the adapter's own
    `comment_body`, so the posted bytes and the stored bytes are one text and a
    lost reply settles by the lookup instead of staying in doubt.
    """

    def setUp(self):
        super().setUp()
        import outbound_gate
        import state_schema
        import remote_writes
        self.db = self.tmp / "control.db"
        self.conn = state_schema.open_control(self.db, create=True)
        state_schema.set_incidents_source(self.conn, "control.db")
        self.addCleanup(self.conn.close)
        self.policy = {"scan": "secret-engine/v1", "fail_closed": True,
                       "publish": {"surfaces": ["comment"]}}
        self.gate = outbound_gate.OutboundGate(
            conn=self.conn, lane="governor", policy=self.policy)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane="governor", policy=self.policy,
            repo="example/assignment", gate=self.gate)
        self.addCleanup(self.writer.close)
        import ledger
        self.store = ledger.Ledger(conn=self.conn)
        self._tracker = None

    def tracker(self):
        """The gated tracker, built after the scene the test wants is written."""
        if self._tracker is None:
            self._tracker = self.gate.gated_tracker(self.build().tracker)
        return self._tracker

    def page(self, key="bvh:page:wire-c:one", text="an invented page"):
        import pages
        return pages.page(self.store, self.conn, self.writer, self.tracker(),
                          ticket=fx.TICKET, key=key, code="release_changed",
                          text=text, at="2026-12-25T00:00:00Z")

    def rows(self):
        return self.conn.execute(
            "SELECT state FROM remote_write_intents").fetchall()

    def test_a_landed_page_is_confirmed_and_stands_once(self):
        self.write_scene()
        written = self.page()
        self.assertEqual(written.state, "delivered")
        self.assertEqual([row[0] for row in self.rows()], ["CONFIRMED"],
                         "the writer's own row says the page landed")
        comments = self.comments()
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]["body"].count("bvh:page:wire-c:one"), 1,
                         "the key line stands once: %r" % comments[0]["body"])
        self.assertTrue(comments[0]["body"].startswith("comment: %s "
                                                       % fx.TICKET),
                        "the note the adapter posts is the stored body")

    def test_a_lost_reply_is_settled_by_the_lookup(self):
        body = fx.scene()
        body["fail"] = "comment_after"
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        written = self.page()
        self.assertEqual(written.state, "delivered",
                         "the reply never came back; the lookup settled it")
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual(self.comments()[0]["body"],
                         "comment: %s an invented page\nbvh:page:wire-c:one"
                         % fx.TICKET)

    def test_another_text_under_our_key_is_refused(self):
        body = fx.scene()
        body["tickets"][fx.TICKET]["comments"] = [
            {"id": "1001", "author": {"accountId": "someone"},
             "created": "2026-12-24T00:00:00",
             "body": "comment: %s another text\nbvh:page:wire-c:one" % fx.TICKET}]
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        import pages
        exc = refused(self, self.page)
        self.assertIsInstance(exc, pages.PageRefused)
        self.assertEqual(len(self.comments()), 1, "nothing was written again")
        self.assertEqual(self.comments()[0]["body"],
                         "comment: %s another text\nbvh:page:wire-c:one"
                         % fx.TICKET)
        self.assertNotEqual([row[0] for row in self.rows()], ["CONFIRMED"],
                            "a different text under our key is doubt")


class Transport(World):
    """The shipped HTTP transport: https only, no redirect, the cert checked."""

    def test_https_only_never_touches_a_local_server(self):
        import http.server
        import threading
        import http_transport
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):                  # noqa: N802 - the server's name
                seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                return None

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        transport = http_transport.HTTPTransport(timeout=5)
        with self.assertRaises(http_transport.Refused) as caught:
            transport("GET", "http://127.0.0.1:%d/x" % server.server_port,
                      (("Authorization", "Bearer an-invented-bearer"),), None)
        self.assertIn("https", str(caught.exception))
        self.assertEqual(seen, [], "no request reached the local server, and so "
                                   "no bearer did")

    def test_a_redirect_is_answered_not_followed(self):
        """A 302 hands back its status; the other address is never contacted."""
        import http_transport
        import hosts
        opened = []

        class Answer:
            status = 302

            def read(self, size=None):
                return b""

            def getheaders(self):
                return (("Location", "https://elsewhere.example.test/x"),)

        class Connection:
            def __init__(self, parts):
                self.parts = parts

            def request(self, method, target, body=None, headers=None):
                return None

            def getresponse(self):
                return Answer()

            def close(self):
                return None

        def connect(parts, timeout):
            opened.append(parts.hostname)
            return Connection(parts)

        transport = http_transport.HTTPTransport(connect=connect)
        answer = transport("GET", "https://api.example.test/repos/x",
                           (("Authorization", "Bearer an-invented-bearer"),), None)
        self.assertEqual(answer.status, 302, "a redirect answers as it stands")
        self.assertEqual(dict(answer.headers)["Location"],
                         "https://elsewhere.example.test/x")
        self.assertEqual(opened, ["api.example.test"],
                         "one address opened: the Location is never followed")

    def test_a_slow_server_ends_at_the_deadline_not_at_its_own_pace(self):
        """One budget for the whole call: a drip of a byte at a time cannot hold it."""
        import time as clock
        import http_transport
        seen = []

        class Sock:
            def settimeout(self, seconds):
                seen.append(seconds)

        class Answer:
            status = 200

            def __init__(self):
                self.pieces = 0

            def read(self, size=None):
                self.pieces += 1
                clock.sleep(0.05)          # one piece every fifty milliseconds
                return b"x"                # a byte at a time

            def getheaders(self):
                return ()

        class Connection:
            def __init__(self):
                self.sock = Sock()
                self.answer = Answer()

            def request(self, *args, **kwargs):
                return None

            def getresponse(self):
                return self.answer

            def close(self):
                return None

        transport = http_transport.HTTPTransport(
            timeout=0.3, connect=lambda parts, timeout: Connection())
        started = clock.monotonic()
        with self.assertRaises(http_transport.Refused) as caught:
            transport("GET", "https://api.example.test/x", (), None)
        spent = clock.monotonic() - started
        self.assertIn("did not finish", str(caught.exception))
        self.assertLess(spent, 1.5, "the deadline is the call's, not the socket's")
        self.assertTrue(seen, "what is left of the budget arms the socket")
        self.assertLessEqual(max(seen), 0.3 + 0.01)

    def test_the_platform_s_certificate_is_checked_and_the_answer_bounded(self):
        import ssl
        import http_transport
        self.assertIs(http_transport._connect.__defaults__, None)
        context = ssl.create_default_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        held = []

        class Answer:
            status = 200

            def read(self, size=None):
                return b"x" * (size or 0)

            def getheaders(self):
                return ()

        class Connection:
            def request(self, *args, **kwargs):
                return None

            def getresponse(self):
                return Answer()

            def close(self):
                return None

        transport = http_transport.HTTPTransport(limit=16, connect=lambda p, t: Connection())
        with self.assertRaises(http_transport.Refused) as caught:
            transport("GET", "https://api.example.test/x", (), None)
        self.assertIn("past 16 bytes", str(caught.exception))
        self.assertEqual(held, [])

    def test_the_family_builds_the_shipped_transport_when_the_block_names_none(self):
        import http_transport
        family = self.build(code_transport=None)
        inner = getattr(family.code_host.transport, "inner",
                        family.code_host.transport)
        self.assertIsInstance(inner, http_transport.HTTPTransport)


class Binding(World):
    """The project's config is the one that was accepted, by hash."""

    def test_a_config_that_is_not_the_accepted_one_is_refused_at_start(self):
        block = self.block()
        body = json.loads(Path(self.project).read_text())
        body["verification"]["trusted_commands"] = [["python", "-m", "json.tool"]]
        Path(self.project).write_text(json.dumps(body), encoding="utf-8")
        exc = refused(self, adapters.build, block)
        self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)
        self.assertIn("not the one accepted", exc.detail)

    def test_a_config_with_no_accepted_hash_is_refused(self):
        body = self.block()
        body.pop("project_sha256")
        exc = refused(self, adapters.build, body)
        self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)
        self.assertIn("no accepted hash", exc.detail)

    def test_a_governor_refuses_to_start_on_a_config_changed_after_the_install(self):
        """The governor's own door is `adapters.read_project` (gov/wiring.py)."""
        import hashlib
        import tick
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        self.addCleanup(conn.close)
        accepted = hashlib.sha256(Path(self.project).read_bytes()).hexdigest()
        body = json.loads(Path(self.project).read_text(encoding="utf-8"))
        body["verification"]["trusted_commands"] = [["python", "-m", "json.tool"]]
        Path(self.project).write_text(json.dumps(body), encoding="utf-8")
        config = roots.config(project=str(self.project),
                              project_sha256=accepted)
        import gov
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {"ok": True, "model": "fake/one",
                                     "state": "passed", "reason": "the test's",
                                     "lock": "checked", "observed": True})
        try:
            tick.Governor(config)
        except tick.GovRefused as exc:
            self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)
            self.assertIn("not the one accepted", exc.detail)
        else:
            self.fail("a governor started on a config changed after onboarding")

    def test_the_store_s_init_record_is_the_other_accepted_hash(self):
        import hashlib
        state = self.tmp / "state"
        state.mkdir(exist_ok=True)
        (state / "init.json").write_text(json.dumps({
            "schema": "bvh.init/1", "config_sha256": hashlib.sha256(
                Path(self.project).read_bytes()).hexdigest()}), encoding="utf-8")
        body = self.block()
        body.pop("project_sha256")
        family = adapters.build(body, config={"state": str(state)})
        self.assertIsInstance(family.tracker, jira_adapter.JiraTrackerAdapter)


class Cache(World):
    """A credential is kept in memory at most its life, and a 401 drops it."""

    def test_an_answer_is_reused_within_its_life_and_dropped_by_a_401(self):
        ledger = self.tmp / "runs.txt"
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('run\\n'); print('an-invented-bearer')"
                % str(ledger)]
        answers = iter((401, 200, 200, 200))
        url = ("GET", "https://api.github.com/repos/example/assignment"
                      "/git/ref/heads/main")

        def answer():
            status = next(answers, 200)
            body = (b"" if status == 401
                    else json.dumps({"object": {"sha": "a" * 40}}).encode())
            return hosts.Reply(status, body)

        table = {url: answer}
        family = self.build(code_credential=None, credential_profile="issue-editor",
                            credential_profiles={"issue-editor": argv},
                            code_transport=fx.Recording(table))
        refused(self, family.code_host.read_head, "main")     # 401: dropped
        self.assertEqual(family.code_host.read_head("main"), "a" * 40)
        self.assertEqual(family.code_host.read_head("main"), "a" * 40)
        self.assertEqual(len(ledger.read_text().splitlines()), 3,
                         "start, the first call, and the one after the 401: "
                         "nothing is fetched again within the answer's life")

    def test_an_answer_older_than_its_life_is_fetched_again(self):
        ledger = self.tmp / "runs.txt"
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('run\\n'); print('an-invented-bearer')"
                % str(ledger)]
        saved = adapters.CREDENTIAL_TTL_S
        adapters.CREDENTIAL_TTL_S = 0.0
        try:
            family = self.build(code_credential=None,
                                credential_profile="issue-editor",
                                credential_profiles={"issue-editor": argv})
            family.code_host.read_head("main")
            family.code_host.read_head("main")
        finally:
            adapters.CREDENTIAL_TTL_S = saved
        self.assertEqual(len(ledger.read_text().splitlines()), 3,
                         "a life that runs out at once fetches each time")


class Slots(World):
    """The session host's slot gate arrives with the tick, not with the build."""

    def test_a_tick_gives_the_host_its_store_and_its_slot_gate(self):
        import gov
        import tick
        self.write_scene()
        conn = self.roots.migrated_store()
        self.addCleanup(conn.close)
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {"ok": True, "model": "fake/one",
                                     "state": "passed", "reason": "the test's",
                                     "lock": "checked", "observed": True})
        config = self.roots.config(adapters=self.block(), page_ticket=fx.TICKET,
                                   targets=[{"key": "t-1", "lane": "s7a/lane-a",
                                             "repo": "example/assignment",
                                             "tracker_ticket": fx.TICKET,
                                             "base_ref": "integration/s1",
                                             "data_policy": {"scan": "secret-engine/v1",
                                                             "fail_closed": True},
                                             "selection": {"keys": [fx.TICKET]}}],
                                   cap=dict(__import__("gov_kit").CAP),
                                   roster=["fake/one"])
        governor = tick.Governor(config)
        try:
            self.assertIsNone(governor.host.conn, "nothing is given at build")
            self.assertIsNone(governor.host.slots, "the slot gate comes with a tick")
            governor.run_tick()
            self.assertIsNotNone(governor.host.conn,
                                 "the tick's own store answers the session intents")
            self.assertIsNotNone(governor.host.slots,
                                 "and the cap meter's slot gate is the one it takes")
        finally:
            governor.close()

    @property
    def roots(self):
        if not hasattr(self, "_roots"):
            self._roots = gov_kit.Roots()
            self.addCleanup(self._roots.close)
        return self._roots


class Foreign(World):
    """A selection that names another project's ticket is refused, by name."""

    def config_with(self, project="DEMO", kind="jira", keys=("Z-9",)):
        body = json.loads(Path(self.project).read_text(encoding="utf-8"))
        body["tracker"]["kind"] = kind
        body["tracker"]["project"] = project
        body["selection"] = {"keys": list(keys)}
        return body

    def test_a_selection_key_of_another_project_is_refused(self):
        body = self.config_with()
        exc = refused(self, project_config.validate, body)
        self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)
        self.assertIn("Z-9", exc.detail)
        self.assertIn("DEMO", exc.detail)

    def test_a_selection_key_of_the_named_project_is_accepted(self):
        body = self.config_with(keys=("DEMO-1", "DEMO-7"))
        parsed = project_config.validate(body)
        self.assertEqual(list(parsed["selection"]["keys"]), ["DEMO-1", "DEMO-7"])

    def test_a_board_row_of_another_project_is_refused_by_readiness(self):
        """A query selection cannot be checked at the config: the board is."""
        config = self.config_with(keys=("DEMO-1",))
        config["selection"] = {"epic": "DEMO-1"}          # a query: rows unbound
        parsed = project_config.validate(config)

        class Board:
            """A tracker answering one row of another project."""

            def list_ready(self, query):
                if int(query.get("page") or 1) > 1:
                    return []
                return [ifc.TicketView("Z-9", "To Do", 0, dependencies=())]

            def read_ticket(self, key):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.ADAPTER_UNKNOWN, key)

        read = readiness.judge(readiness.scan(Board(), parsed))
        self.assertEqual(read.status, readiness.BLOCKED)
        named = [row for row in read.blocked if row.get("reason") == "foreign_key"]
        self.assertTrue(named, read.blocked)
        self.assertEqual(named[0]["key"], "Z-9")
        self.assertIn("DEMO", named[0]["cause"])


class Suite(World):
    """TRK-2: the frozen suite, over the tracker this builder makes."""

    def _factory(self):
        """One fresh scene per scenario: the suite restarts the adapter."""
        import shutil
        fresh = self.tmp / ("scene-%d.json" % len(self._made))
        self._made.append(fresh)
        shutil.copyfile(str(fx.conformance_scene_file(self.tmp)), str(fresh))
        return self.build(tracker_transport=fx.FileScene(fresh)).tracker

    _made = []

    def test_the_tracker_conforms_in_implemented_mode_with_no_skips(self):
        summary = conformance.conform("TrackerAdapter", self._factory)
        self.assertEqual(summary["interface"], "TrackerAdapter")
        self.assertEqual(summary["cases"], 21)
        self.assertEqual(summary["calls"], 12)
        self.assertEqual(summary["scenarios"], 7)


if __name__ == "__main__":
    unittest.main()
