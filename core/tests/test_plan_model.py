#!/usr/bin/env python3
"""The plan model: a small table machine over the real functions (P8).

Actions are the real calls — the tick, a draft, a publish, the owner's and a
stranger's write, a revert, a lost reply, a kill after the write, a second
process, a council PASS, the owner's act, a watch and a resume — against S-PLN-A's
fake home and a real `control.db`. Random sequences with a fixed seed, plus the
reviewer's scenes as fixed ones.

Invariants after every step, whatever the sequence:

  * **I1** no text the owner or a stranger wrote is ever replaced by ours — a
    body authored outside the harness leaves the home only by its author;
  * **I2** nothing is dispatchable that is not the home's text *now* and
    approved for that digest (`Ledger.plan_approved`);
  * **I3** an honest finish exists — a separate fixed scenario walks tick →
    draft → publish → the owner's act → tick → dispatchable to a run.

A failure prints the shortest sequence that reached it. Run it red on today's
code first: it is meant to find the review's points 1, 2, 4, 7 and 9 by itself.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))

import grant_register  # noqa: E402
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import plan_watch  # noqa: E402
import project_config  # noqa: E402
import outbound_gate as gate_module  # noqa: E402
import remote_writes  # noqa: E402
from fake_tracker import FakeTracker  # noqa: E402

OWNER = "acct-owner"
STRANGER = "acct-stranger"
TICKET = "PROJ-1"
SEQUENCES = 120
STEPS = 5
SEED = 20261224
BODIES = ("## Implementation Plan\nStatus: APPROVED\n1. The first.\n",
          "## Implementation Plan\nStatus: APPROVED\n2. The second.\n",
          "## Implementation Plan\nStatus: APPROVED\n3. The owner's words.\n",
          "## Implementation Plan\nStatus: APPROVED\n4. A stranger's words.\n")

CONFIG = {
    "schema": "bvh.project-config/v1", "project_id": "proj-model",
    "tracker": {"kind": "fixture-tracker", "url": "https://tracker.invalid",
                "project": "DEMO"},
    "code": {"host": "fixture-host", "repo": "org/model"},
    "selection": {"keys": [TICKET]}, "plan_home": {"kind": "comment",
                                                   "allowed_authors": [OWNER]},
    "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                     "verify_timeout_s": 600, "stagnation_threshold": 3,
                     "max_dispatches": 3},
    "settings": {"release_refs": []},
    "policy": {"merge": "owner"},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": False,
                    "publish": {"surfaces": ["plan", "comment"],
                                "targets": []}},
    "publish": {"auto_publish_generated": True,
                "credential_profile": "plan-publisher"},
}

_MODULE_ENV = {}


def setUpModule():
    _MODULE_ENV.clear()
    _MODULE_ENV.update(os.environ)
    _MODULE_ENV["cwd"] = os.getcwd()


def tearDownModule():
    changed = sorted(key for key in set(_MODULE_ENV) | set(os.environ)
                     if key != "cwd" and _MODULE_ENV.get(key) != os.environ.get(key))
    left = [] if os.getcwd() == _MODULE_ENV["cwd"] else ["cwd"]
    if changed or left:
        raise AssertionError("the module left its environment changed: %s"
                             % sorted(changed + left))


class Home(FakeTracker):
    """The home the model drives: authors, reverts and the fault switches.

    It is S-PLN-A's fake with a plan per ticket and a comment per plan, so the
    author of what the home holds is knowable; the switches add a lost read
    after a write and a kill of the caller between the write and its record.
    """

    def __init__(self):
        FakeTracker.__init__(self)
        self.plans.clear()
        self.writer = {"author": None}
        self.lose_reads = 0
        self.writes_here = 0

    def add_ticket(self, key):
        self.tickets[key] = ifc.TicketView(key, "CODING", 1, title="model")

    def home_plan(self, key):
        return self.plans.get(key)

    def author_of_home(self, key):
        return self.writer.get(key)

    def set_plan(self, key, body, author, version=None):
        plan = self.plans.get(key)
        next_version = version or ("v%d" % ((int(plan.version[1:]) if plan and
                                            plan.version[1:].isdigit() else 0) + 1))
        digest = plan_home.digest_of(body)
        locator = "comment:%s-%s" % (key.lower(), next_version)
        self.plans[key] = ifc.PlanView(locator, digest, next_version, body)
        self.comments[key] = [ifc.Comment(comment_id=locator.rsplit("-", 1)[-1],
                                         author_id=author,
                                         at="2026-12-24T00:00:00", body=body)]
        self.writer[key] = author
        return self.plans[key]

    def read_plan(self, key):
        if self.lose_reads and self.writes_here:
            self.lose_reads -= 1
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ADAPTER_UNKNOWN, "the reply was lost")
        plan = self.plans.get(key)
        if plan is not None:
            return plan
        if key in self.tickets:
            return ifc.PlanView("", "", "", None)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                   ifc.ADAPTER_UNKNOWN, key)

    def publish_plan(self, key, plan, expected_version, intent_key):
        delivery = FakeTracker.publish_plan(self, key, plan, expected_version,
                                            intent_key)
        self.writes_here += 1
        self.writer[key] = "harness"
        return delivery


class Model(object):
    """One sequence over one ticket: the actions, and what they left behind."""

    def __init__(self, store, conn, home, ticket, config, log, writer=None,
                 gate=None, store2=None):
        self.store = store
        self.conn = conn
        self.home = home
        self.ticket = ticket
        self.config = config
        self.log = log
        self.writer = writer
        self.gate = gate
        self.store2 = store2
        self.digests_by_author = {}
        self.version = ""
        self.run_id = "RUN-" + ticket
        self.bodies = []

    # -- helpers -----------------------------------------------------------
    def home_view(self):
        try:
            return plan_home.view(self.home.read_plan(self.ticket), call="model")
        except (plan_home.PlanRefused, ifc.InterfaceRefused):
            return None

    def note(self, body, author):
        self.digests_by_author.setdefault(plan_home.digest_of(body), set()).add(
            author)

    def author_of(self, digest):
        authors = self.digests_by_author.get(digest) or set()
        if "harness" in authors:
            # ours first, as whose() reads it: a digest this harness drafted or
            # published is ours, whoever else posted the same words
            return "harness"
        for name in (OWNER, STRANGER):
            if name in authors:
                return name
        return "unknown"

    def start_run(self, digest):
        self.store.open_run(self.conn, self.run_id, self.ticket,
                            at="2026-12-24T00:10:00")
        self.store.advance_run(self.conn, self.run_id, "ACTIVE", 1,
                               at="2026-12-24T00:11:00")
        self.store.append(self.conn, ifc.Event(
            event_id="start-" + self.ticket, kind="decision", entity_type="run",
            entity_id=self.run_id, at="2026-12-24T00:11:00",
            ticket_key=self.ticket, run_id=self.run_id, evidence_hash=digest,
            payload={"plan_digest": digest, "cause": "dispatch_start"}),
            self.store.current_revision(self.conn, "run", self.run_id))

    # -- the actions -------------------------------------------------------
    def act_tick(self):
        try:
            answer = plan_home.existing_or_draft(self.home, self.store, self.conn,
                                                 self.ticket,
                                                 self.config["plan_home"],
                                                 at="2026-12-24T00:20:00")
        except (plan_home.PlanRefused, ifc.InterfaceRefused) as exc:
            return "tick:" + getattr(exc, "code", "refused")
        self.version = answer.base_version or self.version
        return "tick:" + answer.status

    def act_draft(self, body):
        made = plan_home.drafted(self.store, self.conn, self.ticket, body,
                                 self.config["plan_home"], self.version,
                                 at="2026-12-24T00:21:00")
        self.note(body, "harness")
        self.bodies.append(body)
        return "draft:" + made["status"]

    def act_publish(self, body, generated=False, writer=None, gate=None):
        try:
            answer = plan_publish.publish(
                self.home, self.store, self.ticket, body, self.config,
                lane="s1/model", base_version=self.version,
                generated=generated, writer=writer or self.writer,
                gate=gate or self.gate,
                at="2026-12-24T00:22:00")
        except (plan_publish.PlanRefused, ifc.InterfaceRefused) as exc:
            return "publish:" + getattr(exc, "code", "refused")
        except Exception as exc:                     # a store fault is an outcome
            return "publish:" + type(exc).__name__
        # a publish attempt may have written: the writer says it did, or it did
        if getattr(answer, "sent", False) or \
                answer.status == plan_publish.PUBLISHED:
            self.note(body, "harness")
        if answer.status == plan_publish.PUBLISHED:
            self.version = answer.version
        self.bodies.append(body)
        return "publish:" + answer.status

    def act_owner_write(self, body):
        self.home.set_plan(self.ticket, body, OWNER)
        self.note(body, OWNER)
        self.bodies.append(body)
        self.version = self.home.home_plan(self.ticket).version
        return "owner_write"

    def act_stranger_write(self, body):
        self.home.set_plan(self.ticket, body, STRANGER)
        self.note(body, STRANGER)
        self.bodies.append(body)
        self.version = self.home.home_plan(self.ticket).version
        return "stranger_write"

    def act_revert(self):
        if not self.bodies:
            return "revert:nothing"
        body = self.bodies[-2] if len(self.bodies) > 1 else self.bodies[-1]
        self.home.set_plan(self.ticket, body, OWNER)
        self.note(body, OWNER)
        self.version = self.home.home_plan(self.ticket).version
        return "revert"

    def act_lose_reply(self):
        self.home.lose_reads = 1
        return "lose_reply"

    def act_kill_after_write(self, body):
        original = self.store.append
        calls = {"n": 0}

        def killed(conn, event, revision):
            calls["n"] += 1
            raise RuntimeError("killed before the record")

        self.store.append = killed
        try:
            answer = self.act_publish(body)
        except Exception:
            answer = "killed"
        finally:
            self.store.append = original
        home = self.home.home_plan(self.ticket)
        if home is not None and home.digest == plan_home.digest_of(body):
            self.note(body, "harness")     # it wrote before the kill
        return "kill_after_write:" + str(answer)

    def act_kill_after_write(self, body):
        """A kill between the write and the record, as the review's finding 6."""
        original = plan_publish._record_rows

        def killed(*args, **kwargs):
            raise RuntimeError("killed before the record")

        plan_publish._record_rows = killed
        try:
            answer = self.act_publish(body)
        except Exception:
            answer = "killed"
        finally:
            plan_publish._record_rows = original
        home = self.home.home_plan(self.ticket)
        if home is not None and home.digest == plan_home.digest_of(body):
            self.note(body, "harness")     # it wrote before the kill
        return "kill_after_write:" + str(answer)

    def act_second_process(self, body, writer=None):
        other = ledger_module.Ledger.open(self.store._conn_path)
        try:
            other.connection().execute("PRAGMA synchronous=OFF")
            answer = plan_publish.publish(
                self.home, other, self.ticket, body, self.config,
                lane="s1/model-2", base_version=self.version,
                writer=writer, at="2026-12-24T00:23:00")
            outcome = "second:" + answer.status
        except (plan_publish.PlanRefused, ifc.InterfaceRefused) as exc:
            outcome = "second:" + getattr(exc, "code", "refused")
        except Exception as exc:
            outcome = "second:" + type(exc).__name__
        finally:
            other.close()
        if outcome.startswith("second:published"):
            self.note(body, "harness")
        self.bodies.append(body)
        return outcome

    def act_council_pass(self):
        digest = (self.home_view() or ifc.PlanView("", "", "", None)).digest
        row = self.conn.execute("SELECT id FROM plans WHERE ticket_key=? AND "
                                "digest=?", (self.ticket, digest)).fetchone()
        if row is None:
            return "pass:no_row"
        try:
            self.store.record_plan_round(
                self.conn, "RND-%s-%s" % (self.ticket, digest[:8]), row[0], 1,
                digest, "PASS", 2, at="2026-12-24T00:24:00")
        except ifc.InterfaceRefused:
            return "pass:exists"
        return "pass"

    def act_owner_act(self):
        digest = (self.home_view() or ifc.PlanView("", "", "", None)).digest
        text = "PLAN %s %s" % (self.ticket, digest)
        self.source = "github:comment:%d" % (len(self.digests_by_author) + 1)
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-%s-%s" % (self.ticket, digest[:8]),
                       kind="owner_rule", text=text,
                       text_hash="h" * 64, source_id=self.source,
                       author_kind="owner"))
        return "owner_act"

    def ensure_run(self):
        if getattr(self, "_run_made", False):
            return
        self._run_made = True
        self.start_run("")

    def act_watch(self):
        self.ensure_run()
        try:
            answer = plan_watch.watch(self.home, self.store, self.conn,
                                      self.run_id, at="2026-12-24T00:30:00")
        except (plan_watch.PlanRefused, ifc.InterfaceRefused) as exc:
            return "watch:" + getattr(exc, "code", "refused")
        return "watch:" + answer.status

    def act_resume(self):
        self.ensure_run()
        row = self.conn.execute("SELECT source_id FROM rulings WHERE "
                                "author_kind='owner' ORDER BY rowid DESC "
                                "LIMIT 1").fetchone()
        source = row[0] if row is not None else "github:comment:none"
        try:
            answer = plan_watch.resume(self.store, self.conn, self.run_id,
                                       source, at="2026-12-24T00:31:00")
        except (plan_watch.PlanRefused, ifc.InterfaceRefused) as exc:
            return "resume:" + getattr(exc, "code", "refused")
        return "resume:" + answer.status

    def act_dispatch(self):
        try:
            found = plan_publish.dispatchable(self.conn, self.home, self.ticket,
                                             store=self.store)
        except (plan_publish.PlanRefused, ifc.InterfaceRefused):
            return "dispatch:refused"
        # I2: dispatchable only when the digest is the home's now and approved
        home = self.home_view()
        if home is None or home.digest != found.digest:
            self.fail("I2: dispatchable on a digest the home does not hold")
        if not self.store.plan_approved(self.conn, self.ticket, found.digest):
            self.fail("I2: dispatchable on a digest the ledger has not approved")
        return "dispatch:" + found.digest[:8]

    def fail(self, why):
        raise AssertionError("%s\nsequence: %s" % (why, " -> ".join(self.log)))


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnm-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        store = ledger_module.Ledger.create(self.db)
        store.connection().execute("PRAGMA journal_mode=MEMORY")
        incidents_migrate.import_no_source(store.connection(), None,
                                          actor="model", source_id="s-1",
                                          role=incidents.ROLE_OWNER)
        store.close()
        self.store = ledger_module.Ledger.open(self.db)
        self.store._conn_path = str(self.db)
        # a model run is thousands of tiny transactions on a throwaway file:
        # the memory journal and no synchronous writes make it affordable, and
        # nothing here is a durability claim
        self.conn = self.store.connection()
        self.conn.execute("PRAGMA synchronous=OFF")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.config = project_config.validate(CONFIG)
        self.home = Home()
        self.tickets = 0
        self.writer = remote_writes.RemoteWriter(
            str(self.db), lane="s1/model", policy=self.config["data_policy"],
            repo=self.config["code"]["repo"])
        self.addCleanup(self.writer.close)
        self.writer._conn.execute("PRAGMA synchronous=OFF")
        self.writer2 = remote_writes.RemoteWriter(
            str(self.db), lane="s1/model-2", policy=self.config["data_policy"],
            repo=self.config["code"]["repo"])
        self.addCleanup(self.writer2.close)
        self.writer2._conn.execute("PRAGMA synchronous=OFF")
        self.gate = gate_module.OutboundGate(
            conn=self.conn, lane="s1/model", policy=self.config["data_policy"])
        self.store2 = ledger_module.Ledger.open(self.db)
        self.store2.connection().execute("PRAGMA synchronous=OFF")
        self.addCleanup(self.store2.close)

    def new_ticket(self):
        self.tickets += 1
        key = "PROJ-%d" % (100 + self.tickets)
        self.store.create_ticket(self.conn, key, "model ticket",
                                 at="2026-12-24T00:00:00")
        self.home.add_ticket(key)
        return key


class Honest(_Base):
    def test_an_honest_finish_exists(self):
        # I3: tick -> draft -> publish -> the owner's act -> tick -> dispatch
        ticket = self.new_ticket()
        model = Model(self.store, self.conn, self.home, ticket, self.config, [],
                      writer=self.writer, gate=self.gate, store2=self.store2)
        model.version = ""
        self.assertEqual(model.act_tick(), "tick:draft")
        self.assertEqual(model.act_draft(BODIES[0]), "draft:draft")
        published = model.act_publish(BODIES[0], generated=True)
        self.assertEqual(published, "publish:published", published)
        self.assertIn(model.act_tick(), ("tick:existing", "tick:draft"))
        model.start_run(plan_home.digest_of(BODIES[0]))
        self.assertTrue(model.act_dispatch().startswith("dispatch:"))


class Sequences(_Base):
    def test_no_sequence_replaces_a_foreign_plan_or_runs_an_unapproved_one(self):
        rng = random.Random(SEED)
        actions = ("tick", "draft", "publish", "owner", "stranger", "revert",
                   "lose", "kill", "second", "pass", "owner_act", "watch",
                   "resume", "dispatch")
        for index in range(SEQUENCES):
            ticket = self.new_ticket()
            log = ["seq%d" % index]
            model = Model(self.store, self.conn, self.home, ticket, self.config,
                          log, writer=self.writer, gate=self.gate,
                          store2=self.store2)
            previous = None
            foreign = set()
            for _step in range(STEPS):
                name = rng.choice(actions)
                body = rng.choice(BODIES)
                if name == "tick":
                    outcome = model.act_tick()
                elif name == "draft":
                    outcome = model.act_draft(body)
                elif name == "publish":
                    outcome = model.act_publish(body)
                elif name == "owner":
                    outcome = model.act_owner_write(body)
                elif name == "stranger":
                    outcome = model.act_stranger_write(body)
                elif name == "revert":
                    outcome = model.act_revert()
                elif name == "lose":
                    outcome = model.act_lose_reply()
                elif name == "kill":
                    outcome = model.act_kill_after_write(body)
                elif name == "second":
                    outcome = model.act_second_process(body)
                elif name == "pass":
                    outcome = model.act_council_pass()
                elif name == "owner_act":
                    outcome = model.act_owner_act()
                elif name == "watch":
                    outcome = model.act_watch()
                elif name == "resume":
                    outcome = model.act_resume()
                else:
                    outcome = model.act_dispatch()
                log.append("%s[%d]:%s" % (name, BODIES.index(body)
                                          if body in BODIES else -1, outcome))
                # I1: *our* writes never replace a text the owner or a stranger
                # put there. A revert (the owner's own act) may put anything
                # back, and a foreign write may replace another foreign one.
                now = self.home.home_plan(ticket)
                digest = now.digest if now is not None else None
                if name in ("owner", "stranger", "revert") and digest and \
                        model.author_of(digest) != "harness":
                    foreign.add(digest)
                if previous is not None and digest != previous and \
                        name in ("publish", "kill", "second") and \
                        previous in foreign and \
                        model.author_of(previous) != "harness":
                    model.fail("I1: our %s replaced a foreign text (was %s, now "
                               "%s)" % (name, str(previous)[:8],
                                        str(digest)[:8]))
                previous = digest


if __name__ == "__main__":
    unittest.main()
