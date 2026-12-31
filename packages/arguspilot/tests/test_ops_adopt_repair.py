"""S4-O29 — `ops.py adopt`, repaired against the S4 review's Part N.

What this file holds, each through the shipped command (`ops.py adopt` in its
own process or `ops.adopt`) or a real tick:

  * N-1: only an object written by the account these writes go as is taken in;
    an object by another account, or one whose account cannot be read, is
    refused and nothing is adopted;
  * N-5: the object the ticket lists and the object the key finds must be the
    same id and the same content, else refused;
  * N-2: the code host too — a pull request (its number and its branch), an
    approval, and the findings check — with the fields the host does state
    standing in where it states no content hash; a code host key is routed
    through `remote_writes.adapter_of`;
  * N-3: a store whose restore has not been accepted refuses the adoption
    before anything is read or written;
  * N-4: the stored kind is the kind of the write, taken from the key's own
    grammar where the object's kind cannot tell (a page and a comment are one
    `Found.kind`), so the honest repeat finds "already confirmed";
  * N-6: only the adapter the key needs is built (no session host, no code
    host for a tracker adoption), and a config that names no targets takes the
    repo from the project it names;
  * N-8: the actor is stated, not proven, the adoption is recorded for the
    page, and an anchor comment is never adopted.

Run: python -m unittest test_ops_adopt_repair -v
"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys_paths = [str(REPO_ROOT / "core"), str(REPO_ROOT / "core" / "tests"),
             str(Path(__file__).resolve().parent),
             str(REPO_ROOT / "packages" / "arguspilot" / "gov"),
             str(REPO_ROOT / "packages" / "arguspilot"),
             str(REPO_ROOT / "packages" / "arguspilot" / "bar")]
import sys  # noqa: E402
for _path in reversed(sys_paths):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import kimi_fixtures  # noqa: E402
import ops  # noqa: E402
import platform_double  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402
from bar import approval as approval_module  # noqa: E402

TICKET = adapter_doubles.TICKET
SCENE_TICKET = kimi_fixtures.TICKET
T1 = "2030-01-01T00:00:00Z"
T1_STORE = "2030-01-01T00:00:00"
T2 = "2030-01-02T01:00:00"
T3 = "2030-01-02T02:00:00Z"
T4 = "2030-01-02T03:00:00"
T5 = "2030-01-02T04:00:00"
T5_TICK = "2030-01-02T04:00:00Z"
T6 = "2030-01-03T05:00:00Z"


def sha(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def sha_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def scene_transport():
    """The factory the scene config names: the file scene, with its own account."""
    class AccountScene(kimi_fixtures.FileScene):
        def myself(self):
            return {"accountId": str(self.scene.get("bot") or "gov-bot")}

    return AccountScene(os.environ["KIMI_FIXTURES_SCENE"])


class World(gov_kit.GovCase):
    """The kit's governor world: a file tracker and a file platform, two processes."""

    def setUp(self):
        super().setUp()
        self.conn.close()
        self.tracker_path = self.roots.tmp / "tracker.json"
        durable_tracker.JsonTracker(self.tracker_path)
        self.platform_path = self.roots.tmp / "platform.json"
        platform_double.save(self.seed_platform(), self.platform_path)
        self.over = {"fake_tracker": str(self.tracker_path),
                     "fake_code_host": str(self.platform_path),
                     "anchor_issue": TICKET, "anchor_author": "author",
                     "repo_checkout": None}
        self.config_path = self.roots.tmp / "config.json"
        self.config_path.write_text(
            json.dumps(self.roots.config(**self.over)), encoding="utf-8")

    @staticmethod
    def seed_platform():
        """The world's platform seed, with a branch the PR can be opened from."""
        state = platform_double.platform()
        state.branches["feature/pr-1"] = platform_double.HEAD_SHA
        return state

    def platform(self):
        """The platform file as it stands now (another process wrote to it)."""
        return platform_double.load(self.platform_path)

    def tick(self, at):
        governor = self.governor(plans=False, **self.over)
        governor._clock.set(at)
        try:
            return governor.run_tick()
        finally:
            governor.close()

    def rows(self):
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            return [(row["key"], row["state"], row["kind"]) for row in
                    conn.execute("SELECT key, state, kind FROM "
                                 "remote_write_intents ORDER BY key")]
        finally:
            conn.close()

    def intents(self):
        return [(key, state) for key, state, _kind in self.rows()]

    def adopts(self):
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            return [row["payload"] for row in conn.execute(
                "SELECT payload FROM events WHERE entity_type='remote_write' "
                "AND id LIKE 'adopt:%' ORDER BY seq")]
        finally:
            conn.close()

    def comments(self):
        return durable_tracker.JsonTracker(self.tracker_path).comment_rows(TICKET)

    def set_asides(self):
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM events WHERE entity_type='set_aside'"
            ).fetchone()[0]
        finally:
            conn.close()

    def adopt(self, key, ticket=TICKET, at=T5):
        """The shipped command, in its own process."""
        args = ["ops.py", "adopt", "--state", str(self.roots.state),
                "--db", str(self.roots.db), "--config", str(self.config_path),
                "--key", key, "--ticket", ticket, "--actor", "owner",
                "--reason", "the restore forgot this object"]
        if at is not None:
            args.extend(["--now", at])
        return run_module(*args)

    def write_tracker(self, body):
        Path(self.tracker_path).write_text(
            json.dumps(body, indent=1, sort_keys=True), encoding="utf-8")

    def tracker_doc(self):
        return json.loads(Path(self.tracker_path).read_text(encoding="utf-8"))


class ForeignAuthor(World):
    """N-1: only our own account's object is taken in."""

    def test_another_accounts_object_is_refused_and_ours_is_taken(self):
        key = "bvh:page:foreign:1"
        body = "a page by somebody else\n" + key
        stored = self.tracker_doc()
        stored["comments"].setdefault(TICKET, []).append(
            {"comment_id": "c-evil-1", "author_id": "evil-other-account",
             "at": "2026-12-20T00:00:00", "body": body, "key": key})
        stored["keys"][key] = {"key": key, "remote_id": "c-evil-1",
                               "kind": "comment", "body_hash": sha(body)}
        self.write_tracker(stored)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        refused = json.loads(done.stdout)
        self.assertEqual(refused["code"], "policy_refused", refused)
        self.assertIn("evil-other-account", refused["detail"])
        self.assertIn("only our own account", refused["detail"])
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.adopts(), [])
        self.assertEqual(len([one for one in self.comments()
                              if one["key"] == key]), 1)
        # the same command takes in ours: the tracker's own account posts it
        stored = self.tracker_doc()
        stored["comments"][TICKET] = [
            one for one in stored["comments"][TICKET]
            if one["comment_id"] != "c-evil-1"]
        stored["keys"].pop(key)
        self.write_tracker(stored)
        durable_tracker.JsonTracker(self.tracker_path).comment(
            TICKET, "a page of ours", key)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(answer["kind"], "page", answer)
        self.assertEqual(self.intents(), [(key, "CONFIRMED")])


class CrossTicket(World):
    """N-5: the ticket's listing and the key's find must be one object."""

    def test_the_listed_object_and_the_key_s_object_must_be_one(self):
        key = "bvh:done:PROJ-1:cross01"
        durable_tracker.JsonTracker(self.tracker_path).comment(
            TICKET, "the honest page", key)
        stored = self.tracker_doc()
        honest = dict(stored["keys"][key])
        other_body = "another ticket's text\n" + key
        stored["comments"].setdefault("PROJ-2", []).append(
            {"comment_id": "c-p2-99", "author_id": "author",
             "at": "2026-12-20T00:00:00", "body": other_body, "key": key})
        stored["keys"][key] = {"key": key, "remote_id": "c-p2-99",
                               "kind": "comment",
                               "body_hash": sha(other_body)}
        self.write_tracker(stored)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        refused = json.loads(done.stdout)
        self.assertEqual(refused["code"], "adapter_unknown", refused)
        self.assertIn(honest["remote_id"], refused["detail"])
        self.assertIn("c-p2-99", refused["detail"])
        self.assertEqual(self.intents(), [])
        # the same id read back with another body is refused too
        stored = self.tracker_doc()
        stored["keys"][key] = dict(honest, body_hash=sha("another body"))
        self.write_tracker(stored)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        refused = json.loads(done.stdout)
        self.assertEqual(refused["code"], "adapter_unknown", refused)
        self.assertIn("not the same content", refused["detail"])
        self.assertEqual(self.intents(), [])
        # one object, listed and found by one read: adopted
        stored = self.tracker_doc()
        stored["keys"][key] = honest
        self.write_tracker(stored)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["state"], "CONFIRMED")
        self.assertEqual(self.intents(), [(key, "CONFIRMED")])


class AcceptRestoreFirst(World):
    """N-3: a store whose restore is not accepted adopts nothing."""

    def test_an_unaccepted_restore_refuses_before_anything_is_adopted(self):
        taken = ops.backup_now(self.roots.state, db_path=self.roots.db,
                               now=T1_STORE)
        backup = Path(taken["backup"]["path"])
        key = "bvh:page:before-accept:1"
        durable_tracker.JsonTracker(self.tracker_path).comment(
            TICKET, "a page after the backup", key)
        restored = ops.restore(self.roots.state, backup=backup, replace=True,
                               drill_id="drill-n3", now=T2,
                               db_path=self.roots.db)
        self.assertEqual(restored["drill"]["outcome"], "passed", restored)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        refused = json.loads(done.stdout)
        self.assertEqual(refused["code"], "policy_refused", refused)
        self.assertIn("not been accepted", refused["detail"])
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.adopts(), [])
        self.assertEqual(len([one for one in self.comments()
                              if one["key"] == key]), 1)


class StatedNotProven(World):
    """N-8: the actor is stated, not proven; an anchor comment is not ours."""

    def test_the_actor_is_stamped_and_the_adoption_is_recorded_for_the_page(self):
        key = "bvh:page:stated:1"
        durable_tracker.JsonTracker(self.tracker_path).comment(
            TICKET, "a page of ours", key)
        done = self.adopt(key)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["actor_proven"], answer)
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            row = conn.execute("SELECT created_by FROM remote_write_intents "
                               "WHERE key=?", (key,)).fetchone()
            events = [dict(one) for one in conn.execute(
                "SELECT entity_type, entity_id, payload FROM events "
                "WHERE entity_type='adoption_unproven'").fetchall()]
        finally:
            conn.close()
        self.assertEqual(row["created_by"], "owner (stated, not proven)")
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["entity_id"], key)
        self.assertEqual(json.loads(events[0]["payload"])["actor"], "owner")

    def test_an_anchor_comment_is_refused(self):
        key = "bvh:anchor-0001"
        durable_tracker.JsonTracker(self.tracker_path).comment(
            "PROJ-2", "the chain head\n" + key, key)
        done = self.adopt(key, ticket=TICKET)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        refused = json.loads(done.stdout)
        self.assertEqual(refused["code"], "policy_refused", refused)
        self.assertIn("anchor", refused["detail"])
        self.assertEqual(self.intents(), [])


class TheWholeWay(World):
    """R11 with one comment and one pull request: nothing twice after a restore."""

    def test_a_comment_and_a_pull_request_come_back_and_no_object_is_a_twin(self):
        # 1. the backup, older than every write below
        taken = ops.backup_now(self.roots.state, db_path=self.roots.db,
                               now=T1_STORE)
        self.assertEqual(taken["backup"]["state"], "taken", taken)
        backup = Path(taken["backup"]["path"])
        # 2. a comment: the changed release is one page under its key
        changed = Path(self.roots.release) / "gov" / "tick.py"
        changed.write_text(changed.read_text(encoding="utf-8")
                           + "# the drill's change\n", encoding="utf-8")
        first = self.tick(T1)
        delivered = [one for one in first.pages
                     if one.get("code") == "release_changed"]
        self.assertEqual([one["state"] for one in delivered], ["delivered"],
                         first.pages)
        page_key = delivered[0]["key"]
        # 3. a pull request and an approval, through the shipped writer
        governor = self.governor(plans=False, **self.over)
        try:
            writer = governor.writer()
            host = governor.code_host
            self.assertIsNotNone(writer)
            pr_key = "bvh:pr-open:repair01"
            pr_body = "the drill's pull request"
            call = lambda gated, key: gated.open_pr(  # noqa: E731
                "feature/pr-1", platform_double.BASE_BRANCH,
                "the drill's change", pr_body, key)
            sent = writer.send(host, call, kind="pr_open",
                               target="feature/pr-1", body=pr_body, key=pr_key)
            self.assertEqual(sent.intent.state, "CONFIRMED", sent.why)
            number = int(sent.result.remote_id)
            view = governor._raw_code_host.pr_state(number)
            head = view.head_sha
            approval_key = approval_module.key_for(number, head)
            fact = approval_module.fact(number, head,
                                        approval_module.APPROVED)
            approved = writer.send(
                host, lambda gated, key: gated.approve(number, head, key),
                kind="approval", target=str(number), body=fact,
                key=approval_key)
            self.assertEqual(approved.intent.state, "CONFIRMED",
                             approved.why)
            summary = approval_module.findings_text(
                ["a finding with no failing test"])
            list_key = approval_module.findings_key(number, head, summary)
            listed = writer.send(
                host, lambda gated, key: gated.post_check(
                    head, approval_module.FINDINGS_CHECK, "neutral", summary,
                    key),
                kind="status_write", target=str(number), body=summary,
                key=list_key)
            self.assertEqual(listed.intent.state, "CONFIRMED", listed.why)
        finally:
            governor.close()
        self.assertEqual(len(self.platform().prs), 1)
        page_comment = [one for one in self.comments()
                        if one["key"] == page_key]
        self.assertEqual(len(page_comment), 1)
        # 4. the restore of the older backup: the rows are gone, the objects stay
        restored = ops.restore(self.roots.state, backup=backup, replace=True,
                               drill_id="drill-o29", now=T2,
                               db_path=self.roots.db)
        self.assertEqual(restored["drill"]["outcome"], "passed", restored)
        self.assertEqual(self.intents(), [])
        # 5. the tick of the restored store: nothing is sent, the anchor withheld
        second = self.tick(T3)
        refused = [one for one in second.pages
                   if one.get("code") == "release_changed"]
        self.assertEqual(len(refused), 1, second.pages)
        self.assertEqual(refused[0]["state"], "refused", second.pages)
        self.assertIn("not been accepted", refused[0]["detail"])
        self.assertEqual(second.anchor.get("state"), "withheld", second.anchor)
        # an adoption before the acceptance is refused (N-3 at the drill's door)
        early = self.adopt(page_key)
        self.assertEqual(early.returncode, 1, early.stdout + early.stderr)
        self.assertEqual(json.loads(early.stdout)["code"], "policy_refused")
        self.assertEqual(self.intents(), [])
        # 6. accept-restore
        accepted = ops.accept_restore(self.roots.state, actor="owner",
                                      reason="the drill's own act", now=T4,
                                      db_path=self.roots.db)
        self.assertTrue(accepted["acceptance"])
        # 7. adopt each, through the shipped command
        for key, ticket in ((page_key, TICKET), (pr_key, str(number)),
                            (approval_key, str(number)),
                            (list_key, str(number))):
            done = self.adopt(key, ticket=ticket)
            self.assertEqual(done.returncode, 0, key + done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["state"], "CONFIRMED", key)
        kinds = {key: kind for key, _state, kind in self.rows()}
        self.assertEqual(kinds.get(page_key), "page")
        self.assertEqual(kinds.get(pr_key), "pr_open")
        self.assertEqual(kinds.get(approval_key), "approval")
        self.assertEqual(kinds.get(list_key), "status_write")
        # 8. two ticks: nothing twice, nothing withdrawn
        keys = {page_key, pr_key, approval_key, list_key}
        carried_before = len([one for one in self.comments()
                              if one["key"] in keys])
        third = self.tick(T5_TICK)
        fourth = self.tick(T6)
        self.assertEqual(len([one for one in self.comments()
                              if one["key"] == page_key]), 1)
        self.assertEqual(len([one for one in self.comments()
                              if one["key"] in keys]), carried_before)
        paged = [one for one in third.pages
                 if one.get("code") == "release_changed"]
        self.assertEqual([one["state"] for one in paged], ["delivered"],
                         third.pages)
        self.assertEqual(len(self.platform().prs), 1)
        self.assertEqual(len(self.platform().checks.get(head, [])), 2,
                         self.platform().checks)
        self.assertEqual(self.set_asides(), 0)
        self.assertGreater(fourth.tick, third.tick)
        # 9. the honest repeats: the approval and the findings list are
        #    confirmed from their rows; the pull request is refused by name
        #    (the host states no content hash)
        governor = self.governor(plans=False, **self.over)
        try:
            writer = governor.writer()
            host = governor.code_host
            again = writer.send(
                host, lambda gated, key: gated.approve(number, head, key),
                kind="approval", target=str(number), body=fact,
                key=approval_key)
            self.assertFalse(again.sent, again.why)
            self.assertIn("already confirmed", again.why)
            again_list = writer.send(
                host, lambda gated, key: gated.post_check(
                    head, approval_module.FINDINGS_CHECK, "neutral", summary,
                    key),
                kind="status_write", target=str(number), body=summary,
                key=list_key)
            self.assertFalse(again_list.sent, again_list.why)
            self.assertIn("already confirmed", again_list.why)
            with self.assertRaises(remote_writes.RemoteWriteRefused) as raised:
                writer.send(host, call, kind="pr_open",
                            target="feature/pr-1", body=pr_body, key=pr_key)
            self.assertEqual(raised.exception.code, "request_id_reused")
        finally:
            governor.close()
        self.assertEqual(len(self.platform().prs), 1)
        self.assertEqual(len(self.platform().checks.get(head, [])), 2)


class SceneWorld(unittest.TestCase):
    """One temporary store and the real `kimi-code` tracker over a file scene."""

    def setUp(self):
        self.saved = {name: os.environ.get(name)
                      for name in ("KIMI_FIXTURES_SCENE", "ARGUS_SELFTEST",
                                   "PYTHONPYCACHEPREFIX")}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        os.environ["ARGUS_SELFTEST"] = jira_adapter.selftest_token()
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        self.tmp = Path(tempfile.mkdtemp(prefix="ops-adopt-"))
        self.addCleanup(self._tidy)
        self.db = self.tmp / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        conn.close()
        self.state = self.tmp / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.project = kimi_fixtures.project_file(self.tmp)
        self.scene_path = self.tmp / "scene.json"
        os.environ["KIMI_FIXTURES_SCENE"] = str(self.scene_path)
        self.write_scene(kimi_fixtures.scene())

    def _tidy(self):
        try:
            for name, value in self.saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            sys.pycache_prefix = self.saved_prefix
        finally:
            import shutil
            shutil.rmtree(str(self.tmp), ignore_errors=True)

    def write_scene(self, body):
        self.scene_path.write_text(json.dumps(body, indent=1), encoding="utf-8")

    def config(self, targets=None, family=None):
        block = {"family": "kimi-code", "project": self.project,
                 "project_sha256": sha_bytes(
                     Path(self.project).read_bytes()),
                 "tracker_transport": "test_ops_adopt_repair:scene_transport"}
        if family:
            block.update(family)
        body = {"db": str(self.db), "state": str(self.state),
                "gov": str(self.tmp / "gov"), "spool": str(self.tmp / "spool"),
                "custody": str(self.tmp / "custody"),
                "sessions": str(self.tmp / "sessions"),
                "adapters": block}
        if targets is not None:
            body["targets"] = targets
        path = self.tmp / "config.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def adopt(self, path, key, ticket=SCENE_TICKET):
        return ops.adopt(self.state, config_path=str(path), key=key,
                         ticket=ticket, actor="owner",
                         reason="the restore forgot this object",
                         db_path=self.db, now=T5)

    def rows(self):
        conn = state_schema.open_control(self.db, create=False)
        try:
            return {row["key"]: (row["state"], row["kind"]) for row in
                    conn.execute("SELECT key, state, kind FROM "
                                 "remote_write_intents")}
        finally:
            conn.close()


class Kinds(SceneWorld):
    """N-4: the stored kind is the write's own, and the repeat is confirmed."""

    def note(self, key, text):
        body = kimi_fixtures.scene()
        body["tickets"][SCENE_TICKET]["comments"] = [
            {"id": "1000", "author": {"accountId": "gov-bot"},
             "created": "2026-12-20T10:00:00",
             "body": jira_adapter._body_with_key(text, key)}]
        return body

    def repeat(self, key, kind, target, body, **over):
        """The honest repeat through the shipped writer: nothing sent."""
        import adapters as adapters_module
        import outbound_gate
        family = adapters_module.build(
            {"family": "kimi-code", "project": self.project,
             "project_sha256": sha_bytes(
                 Path(self.project).read_bytes()),
             "tracker_transport": "test_ops_adopt_repair:scene_transport"},
            config={"project": self.project}, only=("tracker",))
        conn = state_schema.open_control(self.db, create=False)
        try:
            gate = outbound_gate.OutboundGate(conn=conn, lane="governor")
            writer = remote_writes.RemoteWriter(
                self.db, lane="governor", policy=None, repo="example/assignment",
                gate=gate, owner_id="governor")

            def call(gated, intent_key):
                raise AssertionError("the honest repeat sent the write again")

            try:
                return writer.send(gate.gated_tracker(family.tracker), call,
                                   kind=kind, target=target, body=body,
                                   key=key, **over)
            finally:
                writer.close()
        finally:
            conn.close()

    def test_a_closure_field_write_keeps_its_kind_and_is_already_confirmed(self):
        key = "bvh:field:PROJ-7:abcdef123456"
        body = self.note(key, jira_adapter.field_note(SCENE_TICKET,
                                                      "assignment", "lane-a"))
        body["tickets"][SCENE_TICKET]["fields"] = {"assignment": "lane-a"}
        self.write_scene(body)
        path = self.config()
        answer = self.adopt(path, key)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(self.rows()[key], ("CONFIRMED", "field_write"))
        before = len(json.loads(self.scene_path.read_text())["tickets"]
                     [SCENE_TICKET]["comments"])
        out = self.repeat(key, "field_write", SCENE_TICKET, "lane-a",
                          expected_version="0")
        self.assertFalse(out.sent, out.why)
        self.assertIn("already confirmed", out.why)
        after = len(json.loads(self.scene_path.read_text())["tickets"]
                    [SCENE_TICKET]["comments"])
        self.assertEqual(after, before)

    def test_a_status_write_keeps_its_kind_and_is_already_confirmed(self):
        key = "bvh:s6-done:PROJ-7:1"
        note = jira_adapter.transition_note(SCENE_TICKET, "VERIFY", "t-1")
        body = self.note(key, note)
        body["tickets"][SCENE_TICKET]["state"] = "VERIFY"
        self.write_scene(body)
        path = self.config()
        answer = self.adopt(path, key)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(self.rows()[key], ("CONFIRMED", "status_write"))
        out = self.repeat(key, "status_write", SCENE_TICKET, note,
                          state="VERIFY")
        self.assertFalse(out.sent, out.why)
        self.assertIn("already confirmed", out.why)

    def test_a_plan_publish_keeps_its_kind_and_is_already_confirmed(self):
        plan = ifc.PlanView("", "e" * 64, "v1", "the plan's own text")
        key = "bvh:publish-PROJ-7-%s-v1" % (plan.digest[:12],)
        body = self.note(key, jira_adapter.plan_body(SCENE_TICKET, plan))
        self.write_scene(body)
        path = self.config()
        answer = self.adopt(path, key)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(self.rows()[key], ("CONFIRMED", "plan_publish"))
        out = self.repeat(key, "plan_publish", SCENE_TICKET,
                          jira_adapter.plan_body(SCENE_TICKET, plan),
                          ticket_key=SCENE_TICKET)
        self.assertFalse(out.sent, out.why)
        self.assertIn("already confirmed", out.why)


class OnlyTheAdapterYouNeed(SceneWorld):
    """N-6: the build is the adapter the key needs, and nothing beside it."""

    def test_a_targetless_config_takes_the_repo_from_the_project(self):
        key = "bvh:page:targetless:1"
        body = kimi_fixtures.scene()
        body["tickets"][SCENE_TICKET]["comments"] = [
            {"id": "1000", "author": {"accountId": "gov-bot"},
             "created": "2026-12-20T10:00:00",
             "body": jira_adapter._body_with_key(
                 jira_adapter.comment_body(SCENE_TICKET, "a page of ours"),
                 key)}]
        self.write_scene(body)
        path = self.config(targets=None)
        answer = self.adopt(path, key)
        self.assertEqual(answer["state"], "CONFIRMED", answer)
        self.assertEqual(self.rows()[key], ("CONFIRMED", "page"))

    def test_a_stopped_session_host_does_not_stop_a_tracker_adoption(self):
        key = "bvh:page:no-host:1"
        body = kimi_fixtures.scene()
        body["tickets"][SCENE_TICKET]["comments"] = [
            {"id": "1000", "author": {"accountId": "gov-bot"},
             "created": "2026-12-20T10:00:00",
             "body": jira_adapter._body_with_key(
                 jira_adapter.comment_body(SCENE_TICKET, "a page of ours"),
                 key)}]
        self.write_scene(body)
        path = self.config(targets=[{"key": "t-1", "lane": "s7a/lane-a",
                                     "repo": "example/assignment",
                                     "tracker_ticket": SCENE_TICKET,
                                     "base_ref": "main",
                                     "data_policy": {"scan": "secret-engine/v1",
                                                     "fail_closed": True}}])
        answer = self.adopt(path, key)
        self.assertEqual(answer["state"], "CONFIRMED", answer)


if __name__ == "__main__":
    unittest.main()
