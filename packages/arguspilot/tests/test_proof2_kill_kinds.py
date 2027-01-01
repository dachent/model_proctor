#!/usr/bin/env python3
"""LED-4: a governor process killed after each kind's write, before its row.

The reviewer's rows (lanes/s1/recut-rc-2.md, LED-4#3, #4, #5, #7, #8) said the
pinned all-kinds fixture called the adapter inside the test process and
reconciled on the same writer, and the one crash fixture killed only a comment
writer: "killed after each kind of remote write" was never a process for most
kinds. This node runs the shipped `RemoteWriter` in a **child process** over the
durable stand-ins a real platform gives (the tracker's own file, a code host's
own file), kills it with `os._exit` right after the write returned and before
its result row, then restarts in a fresh writer: one object under the key, one
completed row, and nothing written a second time.

Run: python -m unittest test_proof2_kill_kinds -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG / "bar", _PKG, _REPO / "core", _REPO / "core" / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s1/kill"
REPO = "example/repo"
TICKET = adapter_doubles.TICKET
SEED = "a" * 40
BASE = "b" * 40


class ObjectStore(object):
    """One file the platform writes before it answers; a second process reads it.

    The object shapes are the ones the shipped doubles answer: a `Found` by the
    intent key, with the kind the platform reports and, where a content hash is
    read, its hash; never a stored row of ours.
    """

    def __init__(self, path, kind):
        self.path = Path(path)
        self.kind = kind
        self.data = self._load()

    def _load(self):
        if not self.path.exists():
            return {"objects": {}, "refs": {BASE: SEED}, "prs": {}, "number": 0,
                    "writes": 0}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self):
        temporal = self.path.with_name(self.path.name + ".tmp")
        temporal.write_text(json.dumps(self.data, sort_keys=True),
                            encoding="utf-8")
        os.replace(str(temporal), str(self.path))

    # -- the platform's answers ------------------------------------------
    def put(self, key, remote_id, found_kind, body=None):
        entry = {"remote_id": remote_id, "kind": found_kind}
        if body is not None:
            entry["hash"] = remote_writes.body_hash(body)
        self.data["objects"][key] = entry
        self.data["writes"] = int(self.data.get("writes") or 0) + 1

    def lookup_by_key(self, intent_key):
        entry = self.data["objects"].get(intent_key)
        if entry is None:
            raise ifc.InterfaceRefused("Platform", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return ifc.Found(intent_key, entry["remote_id"], entry["kind"],
                         body_hash=entry.get("hash"))

    def read_comments(self, key):
        return [ifc.Comment(comment_id=name, author_id="author", at="t",
                            body=entry.get("body"),
                            key=intent_key)
                for intent_key, entry in self.data["objects"].items()
                if entry.get("ticket") == key]

    def writes(self):
        return int(self.data.get("writes") or 0)


class CustodyStore(ObjectStore):
    """The custody store's own file: its objects report the custody kind."""

    def comment(self, ticket, body, intent_key):
        self.put(intent_key, "custody-" + intent_key, "custody", body)
        entry = self.data["objects"][intent_key]
        entry["body"] = body
        entry["ticket"] = ticket
        self._save()
        return ifc.Delivery("written", key=intent_key,
                            remote_id="custody-" + intent_key, read_back=body)

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)


class CodeHostStore(ObjectStore):
    """A code host in one file: branch, pull request, merge, check, approval."""

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)

    def read_head(self, ref):
        return self.data["refs"].get(ref) or SEED

    def create_branch(self, name, rev, intent_key):
        self.data["refs"][name] = rev or SEED
        self.put(intent_key, name, "branch")
        self._save()
        return ifc.RefWrite(name, self.data["refs"][name], True, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        self.data["number"] = int(self.data.get("number") or 0) + 1
        number = self.data["number"]
        self.data["prs"][str(number)] = {
            "head": self.data["refs"].get(head_ref) or head_ref,
            "base": self.data["refs"].get(base_ref) or base_ref,
            "base_ref": base_ref, "state": "open"}
        self.put(intent_key, "pr-%d" % number, "pr", body)
        self._save()
        return ifc.Delivery("written", key=intent_key,
                            remote_id="pr-%d" % number, read_back=body)

    def pr_state(self, number):
        one = self.data["prs"][str(int(number))]
        return ifc.PrView(REPO, int(number), "s1/head", one["head"],
                          one.get("base_ref") or "main", one.get("base") or BASE,
                          "agent-bot", one.get("state") or "open")

    def merge(self, number, expected_head, expected_base, message, intent_key):
        one = self.data["prs"][str(int(number))]
        one["state"] = "merged"
        self.put(intent_key, str(int(number)), "merge", None)
        self._save()
        return ifc.Delivery("merged", key=intent_key,
                            remote_id=str(int(number)), read_back=message)

    def post_check(self, sha, name, state, summary, intent_key):
        self.put(intent_key, "check-" + name, "check", None)
        self._save()
        return ifc.Delivery("written", key=intent_key,
                            remote_id="check-" + name, read_back=summary)

    def approve(self, number, expected_head, intent_key):
        self.put(intent_key, "approval-%d" % int(number), "approval", None)
        self._save()
        return ifc.Delivery("written", key=intent_key,
                            remote_id="approval-%d" % int(number))

    def revoke_approval(self, number, intent_key):
        self.data["objects"].pop(intent_key, None)
        self._save()
        return ifc.Delivery("written", key=intent_key,
                            remote_id="approval-%d" % int(number))

    def read_pr_comments(self, number):
        return []

    def validate_delivery(self, repo, number, expected):
        return expected


class Tracks(object):
    """Where one case's stores are, and how a process opens them."""

    def __init__(self, root):
        self.root = Path(root)
        self.tracker_path = self.root / "tracker.json"
        self.host_path = self.root / "host.json"
        self.custody_path = self.root / "custody.json"
        self.db = self.root / "control.db"

    def tracker(self):
        return durable_tracker.JsonTracker(self.tracker_path)

    def host(self):
        return CodeHostStore(self.host_path, "code_host")

    def custody(self):
        return CustodyStore(self.custody_path, "custody")

    def adapter(self, role):
        return {"tracker": self.tracker, "code_host": self.host,
                "custody": self.custody}[role]()


def template_root():
    """One migrated store per process; a case copies it."""
    if not getattr(template_root, "root", None):
        folder = Path(tempfile.mkdtemp(prefix="bvh-kill-template-"))
        (folder / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        conn = schema.open_control(folder / "control.db", create=True)
        incidents_migrate.import_json(conn)
        conn.close()
        template_root.root = folder
    return template_root.root


class Project(object):
    def __init__(self, root, *, now=1000.0):
        self.tracks = Tracks(root)
        origin = template_root()
        self.tracks.root.mkdir(parents=True, exist_ok=True)
        for name in ("control.db", "control.db-wal", "control.db-shm",
                     "incidents.json"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name),
                                str(self.tracks.root / name))
        self.now = float(now)
        self.conn = schema.open_control(self.tracks.db, create=False)
        self.gate = outbound_gate.OutboundGate(
            conn=self.conn, lane=LANE, policy=POLICY)
        self.leases = leases_module.LeaseStore(
            self.tracks.db, clock=lambda: remote_writes._iso(self.now))
        self.writer = self.writer_for()

    def writer_for(self):
        return remote_writes.RemoteWriter(
            self.tracks.db, lane=LANE, policy=POLICY, repo=REPO,
            settle_seconds=30, clock=lambda: self.now,
            sleep=lambda seconds: None, lease_store=self.leases)

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:                      # noqa: BLE001
                pass


def gated(project, role):
    """The gate in front of the platform the role names."""
    if role == "code_host":
        return project.gate.gated_code_host(project.tracks.host())
    if role == "custody":
        return project.gate.gated_tracker(project.tracks.custody())
    return project.gate.gated_tracker(project.tracks.tracker())


def plan_for(kind, project, key):
    """(role, target, body, options, call) for one write kind."""
    target, body, options = TICKET, "a note", {}
    role = "tracker"
    if kind in ("comment", "prompt", "anchor_post", "page"):
        def call(adapter, intent_key, target=target, body=body):
            return adapter.comment(target, remote_writes.body_with_key(
                body, intent_key), intent_key)
    elif kind == "custody_export":
        role = "custody"

        def call(adapter, intent_key, target=target, body=body):
            return adapter.comment(target, remote_writes.body_with_key(
                body, intent_key), intent_key)
    elif kind == "plan_publish":
        def call(adapter, intent_key, target=target):
            return adapter.publish_plan(
                target, ifc.PlanView(locator="comment:1", digest="d",
                                     version="v1"), "v1", intent_key)
    elif kind == "field_write":
        version = project.tracks.tracker().read_field(
            TICKET, "assignment").version
        options = {"expected_version": version,
                   "key_placement": "field:assignment"}

        def call(adapter, intent_key, target=target, body=body, version=version):
            return adapter.set_field(target, "assignment", body, version,
                                     intent_key)
    elif kind == "status_write":
        role = "code_host"
        target = "build"

        def call(adapter, intent_key, target=target):
            return adapter.post_check(SEED, "build", "success", "ok",
                                      intent_key)
    elif kind == "push":
        role = "code_host"
        target = "s1/feature"

        def call(adapter, intent_key, target=target):
            return adapter.create_branch(target, SEED, intent_key)
    elif kind in ("pr_open", "pr_merge", "approval"):
        role = "code_host"
        host = project.tracks.host()
        head = "s1/head-" + kind
        host.create_branch(head, SEED, "bvh:pre-" + kind + "-" + key[-6:])
        if kind == "pr_open":
            target = "the pr"

            def call(adapter, intent_key, head=head, body=body):
                return adapter.open_pr(head, "main", "a title",
                                       remote_writes.body_with_key(body,
                                                                   intent_key),
                                       intent_key)
        else:
            number = json.loads(Path(host.path).read_text())["number"] + 1
            host.open_pr(head, "main", "a title", "a body",
                         "bvh:pre-pr-" + kind + "-" + key[-6:])
            target = str(number)

            def call(adapter, intent_key, number=number, head=head, body=body,
                     kind=kind, host=host):
                view = host.pr_state(number)
                if kind == "pr_merge":
                    return adapter.merge(number, view.head_sha, view.base_sha,
                                         body, intent_key)
                return adapter.approve(number, view.head_sha, intent_key)
    else:
        raise LookupError("%r has no case: the writer's table gained a kind"
                          % (kind,))
    return role, target, body, options, call


def killed(project, role, kind, target, body, options, call, key):
    """What the killed process does: begin, claim, write, and die."""
    adapter = gated(project, role)
    intent, mode, _ = project.writer.begin(adapter, kind, target, body=body,
                                           key=key, **options)
    if mode != "new":
        raise RuntimeError("%s: mode %r" % (kind, mode))
    with project.writer.holding() as lease:
        claimed = project.writer.claim(intent, lease)
        call(adapter, claimed.key)
        os._exit(9)


CHILD = r"""
import sys
root, db, role, path, kind, key, now = sys.argv[1:8]
sys.path[:0] = [root + "/packages/arguspilot/tests", root + "/core",
                root + "/core/tests"]
import test_proof2_kill_kinds as kit
world = kit.Project(path, now=float(now))
plan = kit.plan_for(kind, world, key)
kit.killed(world, plan[0], kind, plan[1], plan[2], plan[3], plan[4], key)
"""


def role_for(kind):
    if kind == "custody_export":
        return "custody"
    if kind in ("status_write", "push", "pr_open", "pr_merge", "approval"):
        return "code_host"
    return "tracker"


def objects_under(world, role, kind, key):
    """How many remote objects the platform holds under this key (one, or a bug)."""
    if role == "code_host":
        raw = json.loads(Path(world.tracks.host_path).read_text())
        return sum(1 for one in raw["objects"] if one == key)
    if role == "custody":
        raw = json.loads(Path(world.tracks.custody_path).read_text())
        return sum(1 for one in raw["objects"] if one == key)
    tracker = world.tracks.tracker()
    if kind in ("plan_publish", "status_write"):
        return 1 if key in tracker.keys else 0
    return len([one for one in tracker.comments.get(TICKET, ())
                if getattr(one, "key", None) == key])


def write_count(world, role):
    """How many writes the platform has taken: one per object it holds."""
    if role == "tracker":
        tracker = world.tracks.tracker()
        return sum(len(rows) for rows in tracker.comments.values()) \
            + len(tracker.keys)
    return world.tracks.adapter(role).writes()


class KilledAfterTheWrite(unittest.TestCase):
    def setUp(self):
        remote_writes._CALLS.clear()
        remote_writes._LEFTOVERS.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-kill-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def one(self, kind):
        root = Path(tempfile.mkdtemp(dir=self.tmp, prefix=kind + "-"))
        key = "bvh:killed-" + uuid.uuid4().hex[:12]
        world = Project(root)
        self.addCleanup(world.close)
        plan = plan_for(kind, world, key)
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", CHILD, str(_REPO), str(root),
             plan[0], str(root), kind, key, repr(world.now)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _out, err = child.communicate(timeout=180)
        self.assertEqual(child.returncode, 9, (kind, err[-1500:]))
        return world, kind, key

    def restart(self, world, role):
        world.now += 1000
        adapter = gated(world, role)
        before = write_count(world, role)
        outcomes = world.writer.reconcile(adapter)
        return adapter, before, outcomes

    def test_each_kind_killed_before_its_row_leaves_one_object_and_one_row(self):
        for kind in sorted(remote_writes.KIND_TABLE):
            with self.subTest(kind=kind):
                self.case(kind)

    def case(self, kind):
        world, kind, key = self.one(kind)
        intents = world.writer.pending()
        self.assertEqual(len(intents), 1, (kind, intents))
        self.assertIn(intents[0].state, ("WRITTEN", "OUTCOME_UNKNOWN"), kind)
        row = world.writer.result(intents[0].intent_id)
        self.assertIsNone(row.written_at, (kind, "a killed call has no mark"))
        self.assertEqual(row.outcome, "OUTCOME_UNKNOWN", kind)
        role = role_for(kind)
        _adapter, before, outcomes = self.restart(world, role)
        self.assertEqual(len(outcomes), 1, (kind, [one.why for one in outcomes]))
        outcome = outcomes[0]
        self.assertEqual(outcome.intent.state, "CONFIRMED",
                         (kind, outcome.why))
        self.assertEqual(outcome.result.outcome, "LANDED", (kind, outcome.why))
        after = write_count(world, role)
        self.assertEqual(after, before, (kind, "the restart sent the write "
                                               "again"))
        self.assertEqual(len(world.writer.intents()), 1, kind)
        self.assertEqual(world.writer.result(intents[0].intent_id).outcome,
                         "LANDED", kind)
        self.assertEqual(objects_under(world, role, kind, key), 1,
                         (kind, "one remote object"))
        if kind == "pr_merge":
            # the landed merge is attributed to the PR the batch's own intent
            # named: the completed row and its object are that PR
            self.assertEqual(outcome.result.remote_id, intents[0].target, kind)


if __name__ == "__main__":
    unittest.main()
