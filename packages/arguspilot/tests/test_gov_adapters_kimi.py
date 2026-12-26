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
import conformance  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import project_config  # noqa: E402
import readiness  # noqa: E402
import selftest_gate  # noqa: E402
import kimi_fixtures as fx  # noqa: E402
from bar import hosts  # noqa: E402

ENV = ("ARGUS_SELFTEST", "KIMI_FIXTURES_SCENE")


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
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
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
            import shutil
            shutil.rmtree(str(self.tmp), ignore_errors=True)

    # -- the one block a config carries ------------------------------------
    def block(self, **over):
        body = {"family": "kimi-code", "project": str(self.project),
                "tracker_transport": fx.FileScene(self.scene_path),
                "code_transport": fx.Recording(fx.github_table()),
                "code_credential": fx.credential(),
                "session_root": str(self.host_folder),
                "session_token": str(self.host_folder / "server.token")}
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

    def test_a_status_in_no_list_is_unknown_and_holds_that_ticket(self):
        parsed = json.loads(Path(self.project).read_text())
        self.assertTrue(adapters.holds(parsed, "Waiting"))
        self.assertTrue(adapters.holds(parsed, "Some Other Word"))
        self.assertFalse(adapters.holds(parsed, "To Do"))
        self.assertFalse(adapters.holds(parsed, "Closed"),
                         "a finished ticket is finished, not held")
        self.assertIsNone(adapters.state_of(parsed, "Some Other Word"))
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
            exc = refused(self, self.build, project=path)
            self.assertEqual(exc.code, ifc.NOT_IMPLEMENTED, kind)
            self.assertIn(kind, exc.detail)

    def test_a_code_host_outside_the_bar_s_two_is_refused_by_name(self):
        config = json.loads(Path(self.project).read_text())
        config["code"]["host"] = "gitlab"
        path = fx.project_file(self.tmp / "gitlab", **config)
        exc = refused(self, self.build, project=path)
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
        exc = refused(self, self.build, project=path)
        self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)

    def test_a_missing_code_transport_is_refused_at_start(self):
        exc = refused(self, self.build, code_transport=None)
        self.assertEqual(exc.code, ifc.ADAPTER_REFUSED)
        self.assertIn("transport", exc.detail)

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
                "open(%r, 'a').write('run\\n'); print('tok-invented-0123456789')"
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


class FakeFamily(World):
    """The `fake` family's two file-backed doubles: the tracker and the host."""

    def test_a_fake_code_host_is_kept_in_a_file_beside_the_tracker(self):
        import durable_code_host
        path = self.tmp / "code-host.json"
        family = adapters.build("fake", config={
            "fake_tracker": str(self.tmp / "tracker.json"),
            "fake_code_host": str(path)})
        self.assertIsInstance(family.code_host, durable_code_host.JsonCodeHost)
        self.assertTrue(path.is_file(), "the store is made, empty, at start")
        family.code_host.seed(base_ref="integration/s1")
        again = adapters.build("fake", config={"fake_code_host": str(path)})
        self.assertEqual(again.code_host.read_head("integration/s1"),
                         family.code_host.read_head("integration/s1"),
                         "a second start reads what the first one wrote")
        try:
            family.session_host.fake.stop()
        except Exception:                      # noqa: BLE001 - a stopped host
            pass
        try:
            again.session_host.fake.stop()
        except Exception:                      # noqa: BLE001 - a stopped host
            pass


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
