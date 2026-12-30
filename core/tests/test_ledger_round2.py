#!/usr/bin/env python3
"""test_ledger_round2 — the seven blockers and the should-fix list of review 2.

Each class names one finding from the round-2 review of PR #153 (`40ce8eb`) and
the rule that closes it. Everything here was written and run against `40ce8eb`
first; the red reasons are in the pull request.

  * `Types`     — B3: every field of the wrong type is refused before anything is
                  written, and the chain verifies over the whole grid;
  * `Locked`    — should-fix: a raw sqlite error becomes a documented refusal;
  * `Unit`      — B2: a writer's row and its event are one unit, and event ids
                  carry the entity kind;
  * `KillPoints`— B2: a process killed between the two writes of any writer
                  leaves nothing half-done;
  * `State`     — should-fix and B6: a state step matches the entity's current
                  state, a creation starts in the initial state, every legal
                  path and every illegal step of every entity;
  * `RunResume` — B6: ACTIVE -> PAUSED -> ACTIVE, and the plan/attempt/A-B
                  state writers;
  * `PlanDigest`— B6: the digest only of the newest approved plan;
  * `ManifestPin`— B5: the pin, the scope hashes, the no-op repeat, the plan's
                  twelve ids, a blank pusher;
  * `AbRules`   — should-fix: no PASS on a failed B, unequal manifests or after
                  a FAIL on the same trees; no item after the verdict; a waiver
                  needs a real source and a changed item;
  * `Duplicates`— should-fix: a duplicate mission is a documented refusal
                  (the backup half lives with `core/backup.py`, PR B).

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"
MANIFEST = "docs/g0/manifest.json"


def _event(event_id="EV-1", **overrides):
    values = {"event_id": event_id, "kind": "note", "entity_type": "ticket",
              "entity_id": "PROJ-1", "at": NOW}
    values.update(overrides)
    return ifc.Event(**values)


def path_between(kind, start, target):
    """A shortest legal path of states from `start` to `target`, or None."""
    table = schema.TRANSITIONS[kind]
    if start == target:
        return [start]
    seen = {start: [start]}
    frontier = [start]
    while frontier:
        upcoming = []
        for state in frontier:
            for nxt in table.get(state, ()):
                if nxt in seen:
                    continue
                seen[nxt] = seen[state] + [nxt]
                if nxt == target:
                    return seen[nxt]
                upcoming.append(nxt)
        frontier = upcoming
    return None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-ledger2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def make(self, seed=True, name=None):
        self._made = getattr(self, "_made", 0) + 1
        path = self.tmp / "state" / (name or "c%d.db" % self._made)
        store = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(store.close)
        if seed:
            suite.seed(store)
        return store


# ---------------------------------------------------------------------------
# B3: the type grid.
# ---------------------------------------------------------------------------

WRONG_TYPES = {
    "entity_id int": {"entity_id": 5},
    "entity_id bool": {"entity_id": True},
    "entity_type int": {"entity_type": 7},
    "ticket_key int": {"ticket_key": 7},
    "actor int": {"actor": 7},
    "actor floated": {"actor": 1.5},
    "register_revision text": {"register_revision": "3"},
    "register_revision bool": {"register_revision": True},
    "register_revision huge": {"register_revision": 2 ** 70},
    "sha256 bytes": {"sha256": b"x"},
    "state_to int": {"state_to": 5},
    "event_id int": {"event_id": 5},
    "event_id empty": {"event_id": ""},
    "payload not a dict": {"payload": [1, 2]},
    "payload set value": {"payload": {"a": {1}}},
    "payload int key": {"payload": {1: 1}},
    "payload bytes": {"payload": {"a": b"x"}},
    "payload nan": {"payload": {"a": float("nan")}},
    "payload infinity": {"payload": {"a": float("inf")}},
    "payload big int": {"payload": {"a": 10 ** 40}},
    "payload nested set": {"payload": {"a": [1, {2}]}},
}

RIGHT_TYPES = [
    {"actor": "lead", "ticket_key": "PROJ-1", "register_revision": 3},
    {"payload": {"a": 1, "b": [1, 2.5, None, True], "c": {"d": "e"}}},
    {"payload": {"z": "é漢", "a": {"c": 1, "b": 2}}},
    {"payload": {"a": 2 ** 63 - 1}},
    {"sha256": "a" * 64, "evidence_hash": "b" * 64},
]


class Types(Base):
    def test_every_field_of_the_wrong_type_is_refused(self):
        for label, overrides in WRONG_TYPES.items():
            with self.subTest(field=label):
                store = self.make()
                conn = store.connection()
                event = _event(**overrides)
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, event, 0)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING,
                                 f"{label} was refused as "
                                 f"{caught.exception.code}")
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0], 0,
                    f"{label} wrote a row before refusing")

    def test_the_right_types_are_stored_and_the_chain_verifies(self):
        for overrides in RIGHT_TYPES:
            with self.subTest(event=overrides):
                store = self.make()
                conn = store.connection()
                store.append(conn, _event(**overrides), 0)
                self.assertTrue(store.verify_chain(conn))
                self.assertEqual(store.events("ticket", "PROJ-1")[0].payload,
                                 overrides.get("payload", {}))

    def test_the_stored_row_and_the_hash_agree_for_every_field(self):
        """B3: hash and store the same value — read the row back and rehash."""
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1", actor="lead", ticket_key="PROJ-1",
                                  register_revision=3,
                                  payload={"a": 1, "z": "é漢"}), 0)
        row = conn.execute("SELECT * FROM events WHERE id='EV-1'").fetchone()
        values = {name: row[name] for name in ledger.INSERT_COLUMNS}
        self.assertEqual(row["chain_hash"],
                         ledger.chain_hash(row["prev_hash"], values))
        self.assertEqual(row["payload"], '{"a":1,"z":"\\u00e9\\u6f22"}')


class Locked(Base):
    def test_a_write_lock_held_elsewhere_refuses_with_a_documented_code(self):
        store = self.make(name="control.db")
        other = ledger.Ledger.open(self.tmp / "state" / "control.db")
        self.addCleanup(other.close)
        store.connection().execute("PRAGMA busy_timeout=150")
        other.connection().execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                store.append(store.connection(), _event("EV-1"), 0)
            # the frozen list's word for a busy store (round-3 brief); the next
            # frozen-file change adds it to Ledger's documented append codes
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            other.connection().execute("ROLLBACK")


# ---------------------------------------------------------------------------
# B2: one unit, and event ids that carry the kind.
# ---------------------------------------------------------------------------

class Unit(Base):
    def writers(self, store):
        conn = store.connection()
        return {
            "ticket": lambda: store.create_ticket(conn, "T-1", "a ticket"),
            "mission": lambda: store.create_mission(conn, "M-1", "a mission"),
            "run": lambda: store.open_run(conn, "R-1", "PROJ-1"),
            "attempt": lambda: self._attempt(store, conn),
            "plan": lambda: store.record_plan(conn, "P-1", "PROJ-1", "loc",
                                              "d" * 64),
            "round": lambda: self._round(store, conn),
            "ab run": lambda: store.record_ab_run(conn, "A-1", "A", "t",
                                                  "m" * 64),
            "verdict": lambda: self._verdict(store, conn),
            "waiver": lambda: self._waiver(store, conn),
            "manifest": lambda: self._manifest(store, conn),
        }

    def _attempt(self, store, conn):
        store.open_run(conn, "R-2", "PROJ-1")
        return store.record_attempt(conn, "ATT-1", "R-2", 1, "OPEN")

    def _round(self, store, conn):
        store.record_plan(conn, "P-2", "PROJ-1", "loc", "e" * 64)
        return store.record_plan_round(conn, "RND-1", "P-2", 1, "h" * 64,
                                       "PASS", 2)

    def _verdict(self, store, conn, verdict_id="V-9"):
        store.record_ab_run(conn, "A-" + verdict_id, "A", "t", "m" * 64,
                            status="complete")
        store.record_ab_run(conn, "B-" + verdict_id, "B", "t2", "m" * 64,
                            status="complete")
        return store.record_verdict(
            conn, verdict_id, "s", "A-" + verdict_id, "t", "FAIL", ["p"],
            b_run="B-" + verdict_id, b_tree_sha="t2",
            items=[("I-" + verdict_id, "p", "changed")])

    def _waiver(self, store, conn):
        self._verdict(store, conn)
        return store.waiver(conn, "W-9", "V-9", "p", "C-1", "the owner's waiver")

    def _manifest(self, store, conn):
        return store.import_manifest(conn, ReplyHost("a" * 40, repo_blobs()),
                                     "dachent/model_proctor", "main", "a" * 40,
                                     at=NOW)

    def test_a_refusal_inside_the_callers_transaction_leaves_nothing(self):
        """B2: the caller catches the refusal and commits; the unit is gone."""
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ifc.InterfaceRefused):
            store.create_mission(conn, "M-1", "a mission")
            store.create_mission(conn, "M-1", "a mission")
        conn.execute("COMMIT")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM missions WHERE id='M-1'").fetchone()[0], 1,
            "the refused unit left a half row")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM events WHERE id LIKE 'mission:M-1%'"
        ).fetchone()[0], 1)

    def test_each_writer_commits_its_row_and_its_event_together(self):
        for name in ("ticket", "mission", "run", "attempt", "plan", "round",
                     "ab run", "verdict", "waiver", "manifest"):
            with self.subTest(writer=name):
                store = self.make()
                made = self.writers(store)[name]()
                if name == "waiver":
                    self.assertEqual(store.connection().execute(
                        "SELECT COUNT(*) FROM waivers").fetchone()[0], 1)
                    self.assertEqual(store.connection().execute(
                        "SELECT COUNT(*) FROM events WHERE entity_type='waiver'"
                    ).fetchone()[0], 1)
                elif name == "manifest":
                    self.assertEqual(store.connection().execute(
                        "SELECT COUNT(*) FROM g0_manifest").fetchone()[0], 1)
                    self.assertEqual(store.connection().execute(
                        "SELECT COUNT(*) FROM events WHERE kind='import'"
                    ).fetchone()[0], 1)
                else:
                    self.assertIsInstance(made, ifc.Event)
                    self.assertEqual(store.connection().execute(
                        "SELECT COUNT(*) FROM events WHERE id=?",
                        (made.event_id,)).fetchone()[0], 1)
                self.assertTrue(store.verify_chain(store.connection()))

    def test_event_ids_include_the_entity_kind(self):
        store = self.make()
        conn = store.connection()
        ticket = store.create_ticket(conn, "A-1", "a ticket")
        mission = store.create_mission(conn, "A", "a mission")
        self.assertNotEqual(ticket.event_id, mission.event_id)
        self.assertIn("ticket", ticket.event_id)
        self.assertIn("mission", mission.event_id)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM missions WHERE id='A'").fetchone()[0], 1)

    def test_a_writer_that_fails_after_its_first_write_rolls_back(self):
        store = self.make()
        conn = store.connection()
        original = store.append

        def explode(*args, **kwargs):
            raise ifc.InterfaceRefused("Ledger", "append", ifc.SCHEMA_REFUSED,
                                       "the event write failed")

        store.append = explode
        try:
            with self.assertRaises(ifc.InterfaceRefused):
                store.create_ticket(conn, "T-1", "a ticket")
        finally:
            store.append = original
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE key='T-1'").fetchone()[0], 0,
            "the ticket row survived its own failed event")


WORKER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import ledger

mode, path = sys.argv[2:4]
store = ledger.Ledger.open(path)
conn = store.connection()
if mode == "attempt":
    store.open_run(conn, "K-RUN", "PROJ-1")
elif mode == "round":
    store.record_plan(conn, "K-PLAN", "PROJ-1", "l", "d" * 64)
elif mode == "verdict":
    store.record_ab_run(conn, "K-A", "A", "t", "m" * 64, status="complete")
    store.record_ab_run(conn, "K-B", "B", "t2", "m" * 64, status="complete")
elif mode == "waiver":
    store.record_ab_run(conn, "K-A", "A", "t", "m" * 64, status="complete")
    store.record_ab_run(conn, "K-B", "B", "t2", "m" * 64, status="complete")
    store.record_verdict(conn, "K-V", "s", "K-A", "t", "INCOMPLETE", ["p"],
                         items=[("K-I", "p", "changed")])
store.append = lambda *a, **k: os._exit(9)
if mode == "ticket":
    store.create_ticket(conn, "K-1", "killed")
elif mode == "mission":
    store.create_mission(conn, "K-2", "killed")
elif mode == "run":
    store.open_run(conn, "K-3", "PROJ-1")
elif mode == "plan":
    store.record_plan(conn, "K-4", "PROJ-1", "l", "d" * 64)
elif mode == "attempt":
    store.record_attempt(conn, "K-5", "K-RUN", 1, "OPEN")
elif mode == "round":
    store.record_plan_round(conn, "K-6", "K-PLAN", 1, "h" * 64, "PASS", 2)
elif mode == "ab_run":
    store.record_ab_run(conn, "K-7", "A", "t", "m" * 64)
elif mode == "verdict":
    store.record_verdict(conn, "K-8", "s", "K-A", "t", "FAIL", ["p"],
                         b_run="K-B", b_tree_sha="t2")
elif mode == "waiver":
    store.waiver(conn, "K-9", "K-V", "p", "C-1", "text")
elif mode == "manifest":
    import json
    from pathlib import Path
    manifest = Path(sys.argv[5]) / "docs/g0/manifest.json"
    raw = manifest.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    blobs = {"docs/g0/manifest.json": raw}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (Path(sys.argv[5]) / entry["file"]).read_bytes()

    class Host:
        def read_blob(self, rev, path):
            return blobs[path]

    store.import_manifest(conn, Host(), "dachent/model_proctor", "main",
                          "a" * 40)
os._exit(9)
'''


class KillPoints(Base):
    """B2: a kill between the row and its event leaves nothing behind."""

    def setUp(self):
        super().setUp()
        self.worker = self.tmp / "killer.py"
        self.worker.write_text(WORKER, encoding="utf-8")

    def test_a_kill_between_the_row_and_the_event_leaves_nothing(self):
        cases = (("ticket", "tickets", "key", "K-1", "ticket"),
                 ("mission", "missions", "id", "K-2", "mission"),
                 ("run", "runs", "id", "K-3", "run"),
                 ("plan", "plans", "id", "K-4", "plan"),
                 ("attempt", "attempts", "id", "K-5", "attempt"),
                 ("round", "plan_rounds", "id", "K-6", "plan_round"),
                 ("ab_run", "ab_runs", "id", "K-7", "ab_run"),
                 ("verdict", "ab_verdicts", "id", "K-8", "ab_verdict"),
                 ("waiver", "waivers", "id", "K-9", "waiver"))
        for mode, table, column, key, entity in cases:
            with self.subTest(writer=mode):
                store = self.make()
                subprocess.run([sys.executable, str(self.worker),
                                str(ROOT / "core"), mode, str(self.db),
                                str(ROOT)], check=False, capture_output=True)
                conn = store.connection()
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM %s WHERE %s=?" % (table, column),
                    (key,)).fetchone()[0], 0,
                    f"the killed {mode} writer left its row")
                self.assertEqual(store.events(entity, key), [])
                self.assertTrue(store.verify_chain(conn))

    def test_a_kill_inside_the_manifest_import_leaves_no_manifest(self):
        store = self.make()
        subprocess.run([sys.executable, str(self.worker), str(ROOT / "core"),
                        "manifest", str(self.db), str(ROOT)], check=False,
                       capture_output=True)
        conn = store.connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM g0_manifest"
                                      ).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE "
                                      "kind='import'").fetchone()[0], 0)
        self.assertTrue(store.verify_chain(conn))


# ---------------------------------------------------------------------------
# State: the current state, the initial state, every path.
# ---------------------------------------------------------------------------

INITIAL = {"ticket": "PLAN_DRAFT", "mission": "CREATED", "run": "CREATED",
           "attempt": "OPEN", "plan": "DRAFT", "remote_write": "INTENDED",
           "lease": "held", "grant": "pending", "hold": "held"}


class State(Base):
    def test_a_state_step_must_start_where_the_entity_is(self):
        store = self.make()
        conn = store.connection()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("EV-1", kind="state",
                                      state_from="INTEGRATE",
                                      state_to="DONE"), 0)
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        self.assertEqual(conn.execute(
            "SELECT state FROM tickets WHERE key='PROJ-1'").fetchone()[0],
            "CODING")
        store.append(conn, _event("EV-2", kind="state", state_from="CODING",
                                  state_to="VERIFY"), 0)
        conn.execute("UPDATE tickets SET state='VERIFY', revision=1 "
                     "WHERE key='PROJ-1'")
        store.append(conn, _event("EV-3", kind="state", state_from="VERIFY",
                                  state_to="REVIEW"), 1)

    def test_a_creation_starts_in_the_initial_state_only(self):
        store = self.make()
        conn = store.connection()
        for kind, entity in (("ticket", "T-1"), ("mission", "M-1")):
            with self.subTest(kind=kind):
                wrong = "DONE" if kind == "ticket" else "ACTIVE"
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, _event(
                        "%s-create-1" % entity, kind="state", entity_type=kind,
                        entity_id=entity, state_to=wrong), 0)
                self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
                made = store.append(conn, _event(
                    "%s-create-2" % entity, kind="state", entity_type=kind,
                    entity_id=entity, state_to=INITIAL[kind]), 0)
                self.assertEqual(made.state_to, INITIAL[kind])

    def test_a_state_step_on_an_entity_type_without_states_is_refused(self):
        store = self.make()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(store.connection(), _event(
                "EV-1", kind="state", entity_type="session", entity_id="S-1",
                state_from="imported", state_to="active"), 0)
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)

    def test_every_legal_path_of_every_entity_and_every_illegal_step(self):
        """Every listed pair is accepted from the state it starts in; the rest
        are refused, in every transition table the schema has."""
        for kind in sorted(schema.TRANSITIONS):
            states = schema.VOCABULARIES[kind]
            for start in states:
                for target in states:
                    if start == target and start not in states:
                        continue
                    with self.subTest(kind=kind, start=start, target=target):
                        store = self.make(seed=False, name="c-%s-%s-%s.db"
                                          % (kind, start, target))
                        conn = store.connection()
                        entity = "X-1"
                        walk = path_between(kind, INITIAL[kind], start)
                        self.assertIsNotNone(
                            walk, f"{start} is unreachable in {kind}")
                        previous = None
                        for number, state in enumerate(walk, 1):
                            event = _event("S-%d" % number, kind="state",
                                           entity_type=kind, entity_id=entity,
                                           state_from=previous,
                                           state_to=state)
                            store.append(conn, event, number - 1)
                            previous = state
                        allowed = (start == target
                                   or schema.transition_allowed(kind, start,
                                                                target))
                        if allowed:
                            made = store.append(conn, _event(
                                "S-9", kind="state", entity_type=kind,
                                entity_id=entity, state_from=start,
                                state_to=target), len(walk))
                            self.assertEqual(made.state_to, target)
                        else:
                            with self.assertRaises(ifc.InterfaceRefused) as caught:
                                store.append(conn, _event(
                                    "S-9", kind="state", entity_type=kind,
                                    entity_id=entity, state_from=start,
                                    state_to=target), len(walk))
                            self.assertEqual(caught.exception.code,
                                             ifc.ILLEGAL_TRANSITION)


# ---------------------------------------------------------------------------
# B6: run resume, and the plan/attempt/A-B state writers.
# ---------------------------------------------------------------------------

class RunResume(Base):
    def test_active_paused_active_is_a_legal_path(self):
        store = self.make()
        conn = store.connection()
        store.open_run(conn, "RUN-1", "PROJ-1")
        store.advance_run(conn, "RUN-1", "ACTIVE", 1)
        store.advance_run(conn, "RUN-1", "PAUSED", 2)
        store.advance_run(conn, "RUN-1", "ACTIVE", 3)
        self.assertEqual(conn.execute("SELECT state, revision FROM runs WHERE "
                                      "id='RUN-1'").fetchone()[:],
                         ("ACTIVE", 4))
        ids = [event.event_id for event in store.events("run", "RUN-1")]
        self.assertEqual(len(set(ids)), len(ids), f"event ids collide: {ids}")

    def test_the_plan_attempt_and_ab_state_writers(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64)
        store.advance_plan(conn, "P-1", "PUBLISHED", 1)
        store.advance_plan(conn, "P-1", "VERIFIED", 2)
        store.open_run(conn, "R-0", "PROJ-1")
        store.record_attempt(conn, "ATT-1", "R-0", 1, "OPEN")
        store.advance_attempt(conn, "ATT-1", "COMPLETE", 1)
        store.record_ab_run(conn, "A-1", "A", "t", "m" * 64)
        store.advance_ab_run(conn, "A-1", "running", 1)
        store.advance_ab_run(conn, "A-1", "complete", 2)
        self.assertEqual(conn.execute("SELECT state FROM plans WHERE id='P-1'"
                                      ).fetchone()[0], "VERIFIED")
        self.assertEqual(conn.execute("SELECT state FROM attempts WHERE "
                                      "id='ATT-1'").fetchone()[0], "COMPLETE")
        self.assertEqual(conn.execute("SELECT status FROM ab_runs WHERE "
                                      "id='A-1'").fetchone()[0], "complete")
        with self.assertRaises(ifc.InterfaceRefused):
            store.advance_plan(conn, "P-1", "PUBLISHED", 3)
        with self.assertRaises(ifc.InterfaceRefused):
            store.advance_attempt(conn, "ATT-1", "OPEN", 2)


# ---------------------------------------------------------------------------
# B6: the plan digest.
# ---------------------------------------------------------------------------

class PlanDigest(Base):
    def test_the_digest_is_the_newest_approved_plan(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d1" * 32,
                          state="PUBLISHED")
        store.record_plan_round(conn, "RND-1", "P-1", 1, "d1" * 32, "FAIL", 2)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a plan whose council failed is not approved")
        store.record_plan(conn, "P-2", "PROJ-1", "loc", "d2" * 32,
                          state="PUBLISHED")
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a published plan that never passed is not approved")
        store.record_plan(conn, "P-3", "PROJ-1", "loc", "d3" * 32,
                          state="VERIFIED")
        store.record_plan_round(conn, "RND-3", "P-3", 1, "d3" * 32, "PASS", 2)
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d3" * 32)
        store.record_plan(conn, "P-4", "PROJ-1", "loc", "d4" * 32,
                          state="SUPERSEDED")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d3" * 32,
                         "a newer superseded plan replaced the approved one")

    def test_a_verified_plan_without_a_council_pass_is_not_approved(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d1" * 32,
                          state="VERIFIED")
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"))


# ---------------------------------------------------------------------------
# B5: the manifest pin.
# ---------------------------------------------------------------------------

class ReplyHost:
    """A recorded `CodeHost` reply set: one revision, a map of path -> bytes."""

    def __init__(self, rev, blobs):
        self.rev = rev
        self.blobs = blobs
        self.reads = []

    def read_blob(self, rev, path):
        if rev != self.rev:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN,
                                       f"no revision {rev!r} recorded")
        if path not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.KEY_LOOKUP_MISSING,
                                       f"no blob {path!r}")
        self.reads.append(path)
        return self.blobs[path]


def repo_blobs(scope=None):
    manifest = (ROOT / MANIFEST).read_bytes()
    parsed = json.loads(manifest.decode("utf-8"))
    blobs = {MANIFEST: manifest}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if scope is not None:
        blobs = scope(blobs)
    return blobs


def modified(change):
    blobs = repo_blobs()
    manifest = json.loads(blobs[MANIFEST].decode("utf-8"))
    change(manifest, blobs)
    blobs[MANIFEST] = json.dumps(manifest).encode("utf-8")
    return blobs


class ManifestPin(Base):
    def import_from(self, blobs, sha="a" * 40, pusher="the-owner", ref="main",
                    manifest_id=None):
        store = self.make()
        return store, store.import_manifest(
            store.connection(), ReplyHost(sha, blobs), "dachent/model_proctor",
            ref, sha, pusher=pusher, at=NOW, manifest_id=manifest_id)

    def test_a_branch_name_or_short_sha_is_refused_as_the_pin(self):
        for pin in ("main", "step/evil", "abc", "a" * 39, "a" * 41, "g" * 40,
                    "", "A" * 40 + "b"):
            with self.subTest(pin=pin):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.import_from(repo_blobs(), sha=pin)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_the_scope_hashes_are_stored_and_readable_by_p07(self):
        store, record = self.import_from(repo_blobs())
        scopes = store.manifest_scopes(store.connection())
        self.assertEqual(len(scopes), 12)
        self.assertEqual(scopes["S2"], record.scopes["S2"])
        self.assertEqual(scopes["S2"],
                         ledger.text_hash((ROOT / "docs/g0/scopes/S2.md")
                                          .read_bytes()))
        self.assertEqual(store.manifest_scopes(store.connection(),
                                               record.manifest_id), scopes)

    def test_the_twelve_ids_are_the_plans_twelve(self):
        def renamed(manifest, blobs):
            for number, entry in enumerate(manifest["scopes"]):
                entry["id"] = "Z%d" % number
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.import_from(modified(renamed))
        self.assertIn("S-IMP", str(caught.exception))

        def same_file(manifest, blobs):
            manifest["scopes"][1] = dict(manifest["scopes"][0], id="S99")
        with self.assertRaises(ifc.InterfaceRefused):
            self.import_from(modified(same_file))

    def test_a_second_import_of_the_same_blob_is_a_no_op(self):
        store, first = self.import_from(repo_blobs())
        conn = store.connection()
        events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        second = store.import_manifest(conn, ReplyHost("a" * 40, repo_blobs()),
                                       "dachent/model_proctor", "main",
                                       "a" * 40, at="2026-12-22T00:00:00")
        self.assertEqual(second.manifest_id, first.manifest_id)
        self.assertFalse(second.created)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM g0_manifest"
                                      ).fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events"
                                      ).fetchone()[0], events,
                         "the no-op import wrote an event")

    def test_a_second_import_with_other_content_is_refused(self):
        def other(manifest, blobs):
            entry = manifest["scopes"][0]
            blobs[entry["file"]] = b"# another scope\n"
            entry["sha256"] = ledger.text_hash(b"# another scope\n")
        store, first = self.import_from(repo_blobs())
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.import_manifest(store.connection(),
                                  ReplyHost("a" * 40, modified(other)),
                                  "dachent/model_proctor", "main", "a" * 40)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_a_blank_pusher_is_unknown(self):
        store, record = self.import_from(repo_blobs(), pusher="   ")
        self.assertFalse(record.pusher_recorded)
        self.assertEqual(store.connection().execute(
            "SELECT pusher_recorded FROM g0_manifest").fetchone()[0], 0)


# ---------------------------------------------------------------------------
# The A/B rules.
# ---------------------------------------------------------------------------

class AbRules(Base):
    def runs(self, store, b_status="complete", b_manifest="m" * 64):
        conn = store.connection()
        store.record_ab_run(conn, "A-1", "A", "t", "m" * 64, status="complete")
        store.record_ab_run(conn, "A-2", "A", "t", "m" * 64, status="complete")
        store.record_ab_run(conn, "B-1", "B", "t2", b_manifest, status=b_status)
        return conn

    def test_no_pass_on_a_failed_b_run(self):
        store = self.make()
        conn = self.runs(store, b_status="failed")
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_verdict(conn, "V-1", "s", "A-1", "t", "PASS", ["p"],
                                 b_run="B-1", b_tree_sha="t2",
                                 a_repeat_run="A-2", planted_checked=1)

    def test_no_pass_on_unequal_manifests(self):
        store = self.make()
        conn = self.runs(store, b_manifest="n" * 64)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_verdict(conn, "V-1", "s", "A-1", "t", "PASS", ["p"],
                                 b_run="B-1", b_tree_sha="t2",
                                 a_repeat_run="A-2", planted_checked=1)
        self.assertIn(caught.exception.code,
                      ifc.DOCUMENTED_REFUSALS["Ledger"]["record_verdict"]
                      if "record_verdict" in ifc.DOCUMENTED_REFUSALS["Ledger"]
                      else (ifc.ARGUMENT_MISSING, ifc.STALE_REVISION,
                            ifc.ILLEGAL_TRANSITION, ifc.SCHEMA_REFUSED))

    def test_a_queued_run_is_not_a_run(self):
        store = self.make()
        conn = self.runs(store, b_status="queued")
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p"],
                                 b_run="B-1", b_tree_sha="t2")

    def test_no_pass_after_a_fail_on_the_same_trees(self):
        store = self.make()
        conn = self.runs(store)
        store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p"],
                             b_run="B-1", b_tree_sha="t2")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_verdict(conn, "V-2", "s", "A-1", "t", "PASS", ["p"],
                                 b_run="B-1", b_tree_sha="t2",
                                 a_repeat_run="A-2", planted_checked=1)
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)

    def test_no_item_after_a_final_verdict(self):
        store = self.make()
        conn = self.runs(store)
        store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p"],
                             b_run="B-1", b_tree_sha="t2")
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_ab_item(conn, "I-1", "V-1", "p", "changed")
        # an unfinished verdict takes its items with it
        store.record_verdict(conn, "V-2", "s", "A-1", "t", "INCOMPLETE", ["p"],
                             items=[("I-2", "p", "same")])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ab_items WHERE "
                                      "verdict_id='V-2'").fetchone()[0], 1)

    def test_a_waiver_needs_a_real_owner_source_and_a_changed_item(self):
        store = self.make()
        conn = self.runs(store)
        store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p", "q"],
                             b_run="B-1", b_tree_sha="t2",
                             items=[("I-1", "p", "changed"),
                                    ("I-2", "q", "same")])
        for source in ("", "   "):
            with self.subTest(source=source):
                with self.assertRaises(ifc.InterfaceRefused):
                    store.waiver(conn, "W-x", "V-1", "p", source, "text")
        with self.assertRaises(ifc.InterfaceRefused):
            store.waiver(conn, "W-y", "V-1", "q", "C-1", "text")
        made = store.waiver(conn, "W-1", "V-1", "p", "C-1",
                            "the owner's waiver")
        self.assertEqual(made.item, "p")
        self.assertIsNone(store.waiver_for(conn, "V-9", "p"))


class CreationTwice(Base):
    def test_a_second_creation_is_refused_and_logged_whatever_revision(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("create-first", kind="state",
                                  entity_type="ticket", entity_id="T-1",
                                  state_to="PLAN_DRAFT"), 0)
        for expected in (0, 1):
            with self.subTest(expected=expected):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, _event(
                        "create-again-%d" % expected, kind="state",
                        entity_type="ticket", entity_id="T-1",
                        state_to="PLAN_DRAFT",
                        payload={"request_id": "REQ-%d" % expected}), expected)
                self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        rows = conn.execute("SELECT entity_type, ticket_key FROM events WHERE "
                            "kind='refusal'").fetchall()
        self.assertEqual(len(rows), 2, "the refusals are logged")
        self.assertEqual({tuple(row) for row in rows}, {("request", None)})


class Duplicates(Base):
    def test_a_duplicate_mission_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        store.create_mission(conn, "M-1", "a mission")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.create_mission(conn, "M-1", "again")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

class CreationTwice(Base):
    def test_a_second_creation_is_refused_and_logged_whatever_revision(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("create-first", kind="state",
                                  entity_type="ticket", entity_id="T-1",
                                  state_to="PLAN_DRAFT"), 0)
        for expected in (0, 1):
            with self.subTest(expected=expected):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, _event(
                        "create-again-%d" % expected, kind="state",
                        entity_type="ticket", entity_id="T-1",
                        state_to="PLAN_DRAFT",
                        payload={"request_id": "REQ-%d" % expected}), expected)
                self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        rows = conn.execute("SELECT entity_type, ticket_key FROM events WHERE "
                            "kind='refusal'").fetchall()
        self.assertEqual(len(rows), 2, "the refusals are logged")
        self.assertEqual({tuple(row) for row in rows}, {("request", None)})


class Duplicates(Base):
    def test_a_duplicate_mission_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        store.create_mission(conn, "M-1", "a mission")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.create_mission(conn, "M-1", "again")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

