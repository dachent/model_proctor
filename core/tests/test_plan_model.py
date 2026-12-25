#!/usr/bin/env python3
"""The plan model: a small table machine over the real functions (P8).

Actions are the real calls — the tick, a draft, a publish, the owner's and a
stranger's write, a revert, a lost reply, a kill at either point (before the
write reaches the tracker, and after it but before the record), a second
process, a council PASS, the owner's `PLAN <KEY> <digest>` line, a watch and a
resume — against S-PLN-A's fake home and a real `control.db`. A run is started
by a successful `dispatchable`, with the digest that dispatch bound.

Invariants after every step, whatever the sequence:

  * **I1** no text the owner or a stranger put in the home is ever replaced by
    ours (a revert is the owner's own act, not ours);
  * **I2** nothing is dispatchable that is not the home's text *now* and
    approved for that digest (`Ledger.plan_approved`);
  * **I3** a run is ACTIVE only on the digest the home held at its last watch,
    or on one the owner's line named;
  * **I4** an honest finish exists, and after every kill or lost reply the
    ordinary ticks and one owner's line still lead to a run — checked at the
    end of *every* sequence.

A failure prints the shortest sequence that reached it. Run more than the
in-suite sweep with the module constants, no environment needed:

    python -c "import sys; sys.path.insert(0,'core'); import tests.test_plan_model as m; m.SEQUENCES=2000; m.unittest.main(module=m)"

Run it red on unfixed code first: it found the review's points 1, 2, 4, 5 and
7 by itself, and the lead's L1 (a kill leaves the intent and the home stuck)
and L2 (a resume that names the wrong digest).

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
import outbound_gate as gate_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import plan_watch  # noqa: E402
import project_config  # noqa: E402
import remote_writes  # noqa: E402
from fake_tracker import FakeTracker  # noqa: E402

OWNER = "acct-owner"
STRANGER = "acct-stranger"
TICKET = "PROJ-1"
#: The suite's sweep, and the way to run more: these two constants, no env.
SEQUENCES = 100
STEPS = 6
SEED = 20261224
BODIES = ("## Implementation Plan\nStatus: APPROVED\n1. The first.\n",
          "## Implementation Plan\nStatus: APPROVED\n2. The second.\n",
          "## Implementation Plan\nStatus: APPROVED\n3. The owner's words.\n",
          "## Implementation Plan\nStatus: APPROVED\n4. A stranger's words.\n")

CONFIG = {
    "schema": "bvh.project-config/v1", "project_id": "proj-model",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "DEMO",
                "statuses": {"workable": ["CODING"], "done": ["DONE"],
                             "held": []}},
    "code": {"host": "fixture-host", "repo": "org/model"},
    "selection": {"keys": [TICKET]},
    "plan_home": {"kind": "comment", "allowed_authors": [OWNER]},
    "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                     "verify_timeout_s": 600, "stagnation_threshold": 3,
                     "max_dispatches": 3},
    "settings": {"release_refs": []},
    "policy": {},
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
    """S-PLN-A's fake with a plan per ticket, its author, and fault switches."""

    def __init__(self):
        FakeTracker.__init__(self)
        self.plans.clear()
        self.writer = {}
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
        previous = plan.version[1:] if plan is not None else ""
        number = (int(previous) if previous.isdigit() else 0) + 1
        resolved = version or ("v%d" % number)
        digest = plan_home.digest_of(body)
        locator = "comment:%s-%s" % (key.lower(), resolved)
        self.plans[key] = ifc.PlanView(locator, digest, resolved, body)
        self.comments[key] = [ifc.Comment(comment_id=resolved,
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
    """One sequence over one ticket, with its own counts and invariants."""

    def __init__(self, store, conn, home, ticket, config, log, writer=None,
                 gate=None, counts=None):
        self.store = store
        self.conn = conn
        self.home = home
        self.ticket = ticket
        self.config = config
        self.log = log
        self.writer = writer
        self.gate = gate
        self.counts = counts if counts is not None else {}
        self.digests_by_author = {}
        self.version = ""
        self.run_id = "RUN-" + ticket
        self.bodies = []
        self.history = []
        self.source = None
        self.kills = 0

    # -- bookkeeping -------------------------------------------------------
    def count(self, name, outcome):
        status = outcome.split(":", 1)[1].split(":")[0] if ":" in outcome \
            else outcome
        key = (name, status)
        self.counts[key] = self.counts.get(key, 0) + 1

    def home_view(self):
        try:
            return plan_home.view(self.home.read_plan(self.ticket), call="model")
        except (plan_home.PlanRefused, ifc.InterfaceRefused):
            return None

    def home_digest(self):
        plan = self.home_view()
        return plan.digest if plan is not None else None

    def note(self, body, author):
        self.digests_by_author.setdefault(plan_home.digest_of(body), set()).add(
            author)

    def author_of(self, digest):
        authors = self.digests_by_author.get(digest) or set()
        if "harness" in authors:
            return "harness"
        for name in (OWNER, STRANGER):
            if name in authors:
                return name
        return "unknown"

    def run_row(self):
        row = self.conn.execute("SELECT state FROM runs WHERE id=?",
                                (self.run_id,)).fetchone()
        return row[0] if row is not None else None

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

    def fail(self, why):
        raise AssertionError("%s\nsequence: %s" % (why, " -> ".join(self.log)))

    # -- the actions -------------------------------------------------------
    def act_tick(self):
        try:
            answer = plan_home.existing_or_draft(
                self.home, self.store, self.conn, self.ticket,
                self.config["plan_home"], config=self.config, lane="s1/model",
                at="2026-12-24T00:20:00")
        except (plan_home.PlanRefused, ifc.InterfaceRefused) as exc:
            return "tick:" + getattr(exc, "code", "refused")
        except Exception as exc:
            return "tick:" + type(exc).__name__
        self.version = answer.base_version or self.version
        return "tick:" + answer.status

    def act_draft(self, body):
        try:
            made = plan_home.drafted(self.store, self.conn, self.ticket, body,
                                     self.config["plan_home"], self.version,
                                     at="2026-12-24T00:21:00")
        except (plan_home.PlanRefused, ifc.InterfaceRefused) as exc:
            return "draft:" + getattr(exc, "code", "refused")
        if made["status"] == plan_home.DRAFT:
            self.note(body, "harness")
        self.bodies.append(body)
        return "draft:" + made["status"]

    def act_publish(self, body, generated=False, writer=None, gate=None):
        try:
            answer = plan_publish.publish(
                self.home, self.store, self.ticket, body, self.config,
                lane="s1/model", base_version=self.version,
                generated=generated, writer=writer or self.writer,
                gate=gate or self.gate, at="2026-12-24T00:22:00")
        except (plan_publish.PlanRefused, ifc.InterfaceRefused) as exc:
            return "publish:" + getattr(exc, "code", "refused")
        except Exception as exc:
            return "publish:" + type(exc).__name__
        if getattr(answer, "sent", False) or \
                answer.status == plan_publish.PUBLISHED:
            self.note(body, "harness")
        if answer.status == plan_publish.PUBLISHED:
            self.version = answer.version
        self.bodies.append(body)
        if self.home_digest() is not None:
            self.history.append(self.home_digest())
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
        earlier = [body for body in self.bodies[:-1]]
        if not earlier:
            return "revert:nothing"
        body = earlier[-1]
        self.home.set_plan(self.ticket, body, OWNER)
        self.note(body, OWNER)
        self.bodies.append(body)
        self.version = self.home.home_plan(self.ticket).version
        return "revert"

    def act_lose_reply(self):
        self.home.lose_reads = 1
        return "lose_reply"

    def act_kill_after_write(self, body, when="record"):
        """A kill at one of the two points: before the tracker, or after it."""
        self.kills += 1
        if when == "before":
            original = self.home.publish_plan

            def killed(*args, **kwargs):
                raise RuntimeError("killed before the write")

            self.home.publish_plan = killed
            try:
                answer = self.act_publish(body)
            except Exception:
                answer = "killed"
            finally:
                self.home.publish_plan = original
            return "kill_before:" + str(answer)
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
        if self.home_digest() == plan_home.digest_of(body):
            self.note(body, "harness")
        return "kill_after_write:" + str(answer)

    def act_second_process(self, body):
        other = ledger_module.Ledger.open(self.store._conn_path)
        try:
            other.connection().execute("PRAGMA synchronous=OFF")
            answer = plan_publish.publish(
                self.home, other, self.ticket, body, self.config,
                lane="s1/model-2", base_version=self.version,
                at="2026-12-24T00:23:00")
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
        digest = self.home_digest()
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

    def act_owner_act(self, digest=None):
        """The owner's line: sometimes for the home, sometimes for an older one.

        Each act is its own comment: a fresh source id and ruling id (L5), or
        two acts would share one source and a resume would read an older line.
        """
        if digest is None:
            digest = self.home_digest()
            if digest is None and self.history:
                digest = self.history[-1]
            if digest is None:
                return "owner_act:nothing"
        self.acts = getattr(self, "acts", 0) + 1
        self.source = "github:comment:%d" % (900 + self.acts)
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-%s-%d" % (self.ticket, self.acts),
                       kind="owner_rule",
                       text=plan_home.owner_line(self.ticket, digest),
                       text_hash="h" * 64, source_id=self.source,
                       author_kind="owner"))
        return "owner_act"

    def ensure_run(self):
        """A run starts only by a dispatch that binds it to a plan (L4)."""
        if self.run_row() is not None:
            return True
        try:
            found = plan_publish.dispatchable(self.conn, self.home, self.ticket,
                                             store=self.store)
        except (plan_publish.PlanRefused, ifc.InterfaceRefused):
            return False
        self.start_run(found.digest)
        return True

    def act_watch(self):
        if not self.ensure_run():
            return "watch:no_run"
        try:
            answer = plan_watch.watch(self.home, self.store, self.conn,
                                      self.run_id, at="2026-12-24T00:30:00")
        except (plan_watch.PlanRefused, ifc.InterfaceRefused) as exc:
            return "watch:" + getattr(exc, "code", "refused")
        if answer.status == plan_watch.UNCHANGED and self.run_row() == "ACTIVE":
            self.check_active_on_home()
        return "watch:" + answer.status

    def act_resume(self):
        if not self.ensure_run():
            return "resume:no_run"
        row = self.conn.execute("SELECT source_id FROM rulings WHERE "
                                "author_kind='owner' ORDER BY rowid DESC "
                                "LIMIT 1").fetchone()
        source = row[0] if row is not None else "github:comment:none"
        try:
            answer = plan_watch.resume(self.store, self.conn, self.run_id,
                                       source, home=self.home,
                                       at="2026-12-24T00:31:00")
        except (plan_watch.PlanRefused, ifc.InterfaceRefused) as exc:
            return "resume:" + getattr(exc, "code", "refused")
        return "resume:" + answer.status

    def act_dispatch(self):
        try:
            found = plan_publish.dispatchable(self.conn, self.home, self.ticket,
                                             store=self.store)
        except (plan_publish.PlanRefused, ifc.InterfaceRefused):
            return "dispatch:refused"
        home = self.home_view()
        if home is None or home.digest != found.digest:
            self.fail("I2: dispatchable on a digest the home does not hold")
        if not self.store.plan_approved(self.conn, self.ticket, found.digest):
            self.fail("I2: dispatchable on a digest the ledger has not approved")
        return "dispatch:ok:" + found.digest[:8]

    # -- the invariants ----------------------------------------------------
    def check_active_on_home(self):
        """I3: an ACTIVE run is on the home's digest or one the owner named."""
        if self.run_row() != "ACTIVE":
            return
        home = self.home_digest()
        started = plan_watch.run_digest(self.conn, self.run_id)
        if started is None or started == home:
            return
        accepted = plan_home.owner_act(self.conn, self.last_owner_source())
        if accepted is not None and accepted[1] == started:
            return
        self.fail("I3: the run is ACTIVE on %s while the home holds %s and no "
                  "owner line named it" % (str(started)[:8], str(home)[:8]))

    def last_owner_source(self):
        row = self.conn.execute("SELECT source_id FROM rulings WHERE "
                                "author_kind='owner' ORDER BY rowid DESC "
                                "LIMIT 1").fetchone()
        return row[0] if row is not None else None

    def check_reaches_a_run(self):
        """I4: the ordinary work reaches a run — ticks, the owner's line, a tick.

        Run after *every* sequence, not only after a fault (L5): the check it
        replaces asked for `dispatch:` and accepted `dispatch:refused` too, so
        it could never fail.
        """
        if self.home_digest() is None:
            self.act_publish(self.bodies[-1] if self.bodies else BODIES[0])
        for _ in range(2):
            self.act_tick()
        digest = self.home_digest()
        if digest is not None:
            self.act_owner_act(digest)
            self.act_tick()
        outcome = self.act_dispatch()
        if self.home_digest() is not None and not outcome.startswith("dispatch:ok:"):
            self.fail("I4: ticks and one owner's line did not reach a run (%s, "
                      "home %s)" % (outcome, str(self.home_digest())[:8]))

    def finish(self):
        """The fault cases first, then the same check every sequence gets."""
        self.check_reaches_a_run()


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
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.conn.execute("PRAGMA synchronous=OFF")
        self.config = project_config.validate(CONFIG)
        self.home = Home()
        self.tickets = 0
        self.writer = remote_writes.RemoteWriter(
            str(self.db), lane="s1/model", policy=self.config["data_policy"],
            repo=self.config["code"]["repo"])
        self.addCleanup(self.writer.close)
        self.writer._conn.execute("PRAGMA synchronous=OFF")
        self.gate = gate_module.OutboundGate(
            conn=self.conn, lane="s1/model", policy=self.config["data_policy"])

    def new_ticket(self):
        self.tickets += 1
        key = "PROJ-%d" % (100 + self.tickets)
        self.store.create_ticket(self.conn, key, "model ticket",
                                 at="2026-12-24T00:00:00")
        self.home.add_ticket(key)
        return key

    def model(self, log, counts=None):
        ticket = self.new_ticket()
        return Model(self.store, self.conn, self.home, ticket, self.config, log,
                     writer=self.writer, gate=self.gate, counts=counts)


class Fixed(_Base):
    def act_owner_or_pass(self, model):
        model.act_council_pass()

    def test_l1_a_kill_with_no_draft_is_repaired(self):
        model = self.model(["scene", "kill-after-write"])
        model.act_kill_after_write(BODIES[0], when="record")
        self.assertEqual(model.home_digest(), plan_home.digest_of(BODIES[0]),
                         "the kill wrote before the record")
        outcome = model.act_publish(BODIES[0])
        self.assertIn(outcome, ("publish:published",),
                      "the retry records what the home holds, no second write")
        model.act_tick()
        self.act_owner_or_pass(model)
        model.act_tick()
        self.assertTrue(model.act_dispatch().startswith("dispatch:ok:"),
                        "a kill leaves the plan dispatchable after a PASS")

    def test_l1_a_kill_before_the_write_is_in_doubt_and_retryable(self):
        # nothing reached the tracker: the writer's settle window calls this
        # in doubt (never "stranger text"), and an ordinary publish repairs it
        model = self.model(["scene", "kill-before"])
        model.act_kill_after_write(BODIES[0], when="before")
        self.assertIn(model.act_publish(BODIES[0]),
                      ("publish:unverified", "publish:published"))
        model.finish()

    def test_l2_resume_names_the_home_digest(self):
        model = self.model(["scene", "owner", "tick", "run", "edit", "pause",
                            "revert", "resume"])
        model.act_owner_write(BODIES[0])
        model.act_tick()
        self.assertTrue(model.ensure_run(), "the owner's plan is dispatchable")
        model.home.set_plan(model.ticket, BODIES[1], OWNER)
        model.act_watch()
        model.home.set_plan(model.ticket, BODIES[0], OWNER)
        model.act_watch()
        model.act_owner_act()                       # for the home, which is A
        outcome = model.act_resume()
        self.assertEqual(outcome, "resume:resumed", outcome)

    def test_l6_an_owner_line_endorses_a_strangers_text(self):
        """L6: the line for exactly the home's digest makes that text actionable."""
        model = self.model(["scene", "stranger", "owner-line"])
        model.act_stranger_write(BODIES[3])
        model.act_tick()
        model.act_owner_act()                       # the line for the home
        outcome = model.act_tick()
        self.assertEqual(outcome, "tick:existing", outcome)
        self.assertEqual(model.act_dispatch()[:11], "dispatch:ok",
                         "the endorsed text is dispatchable")
        self.assertEqual(self.home.home_plan(model.ticket).digest,
                         plan_home.digest_of(BODIES[3]),
                         "the stranger's text was never overwritten")

    def test_l6_a_line_for_another_digest_or_a_quote_does_nothing(self):
        model = self.model(["scene", "stranger", "wrong-lines"])
        model.act_stranger_write(BODIES[3])
        # a line for another digest
        model.act_owner_act(plan_home.digest_of(BODIES[0]))
        self.assertEqual(model.act_tick(), "tick:plan_not_actionable")
        # a line that is quoted
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-quoted", kind="owner_rule",
                       text='> PLAN %s %s' % (model.ticket,
                                              plan_home.digest_of(BODIES[3])),
                       text_hash="h" * 64, source_id="github:comment:991",
                       author_kind="owner"))
        self.assertEqual(model.act_tick(), "tick:plan_not_actionable")
        # a line written by somebody who is not the owner
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-relay", kind="owner_rule",
                       text=plan_home.owner_line(model.ticket,
                                                 plan_home.digest_of(BODIES[3])),
                       text_hash="h" * 64, source_id="github:comment:992",
                       author_kind="relay"))
        self.assertEqual(model.act_tick(), "tick:plan_not_actionable")
        # one changed byte ends the acceptance
        model.act_owner_act()
        self.assertEqual(model.act_tick(), "tick:existing")
        model.home.set_plan(model.ticket,
                            BODIES[3].replace("stranger's", "stranger's, edited"),
                            STRANGER)
        self.assertEqual(model.act_tick(), "tick:plan_not_actionable")


class Sequences(_Base):
    def test_no_sequence_replaces_a_foreign_plan_or_runs_an_unapproved_one(self):
        rng = random.Random(SEED)
        actions = ("tick", "tick", "draft", "draft", "publish", "publish",
                   "owner", "owner", "stranger", "revert", "lose", "kill",
                   "second", "pass", "owner_act", "watch", "resume", "dispatch")
        counts = {}
        for index in range(SEQUENCES):
            model = self.model(["seq%d" % index], counts=counts)
            previous = None
            foreign = set()
            if index % 3 == 0:
                # a run that can be paused and resumed: the honest prefix
                model.act_owner_write(BODIES[0])
                model.act_tick()
                model.ensure_run()
                model.act_owner_write(BODIES[1])
                model.act_watch()
                model.act_owner_act()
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
                    outcome = model.act_kill_after_write(
                        body, when=rng.choice(("after", "before")))
                elif name == "second":
                    outcome = model.act_second_process(body)
                elif name == "pass":
                    outcome = model.act_council_pass()
                elif name == "owner_act":
                    outcome = model.act_owner_act(
                        rng.choice((None, None, "older")))
                elif name == "watch":
                    outcome = model.act_watch()
                elif name == "resume":
                    outcome = model.act_resume()
                else:
                    outcome = model.act_dispatch()
                model.count(name, outcome)
                model.log.append("%s[%d]:%s" % (
                    name, BODIES.index(body) if body in BODIES else -1,
                    outcome))
                if outcome.endswith(":nothing") and name == "owner_act":
                    pass
                now = model.home_digest()
                digest = now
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
                model.check_active_on_home()
            model.finish()
            self.assertEqual(model.home_digest() is None or
                             plan_home.current(self.conn, model.ticket) is not None,
                             True)
        # every action reached the state the model exists to show, or the
        # sweep is not covering it
        seen = {}
        for (name, outcome), number in counts.items():
            seen.setdefault(name, set()).add(outcome)
        dead = [name for name in actions if not seen.get(name)]
        self.assertEqual(dead, [], "no sequence ever ran these actions")
        good = {
            "tick": {"existing", "draft"},
            "publish": {"published"},
            "watch": {"unchanged", "material"},
            "resume": {"resumed"},
            "dispatch": {"ok"},
        }
        for name, wanted in good.items():
            self.assertTrue(seen.get(name, set()) & wanted,
                            "%s never reached %s (saw %s)"
                            % (name, wanted, sorted(seen.get(name, ()))))


if __name__ == "__main__":
    unittest.main()
