#!/usr/bin/env python3
"""test_ledger — P02: the ledger's acceptance items, the contract, two processes.

Acceptance items (docs/steps/S2.md, package P02):

  * `led-1-stale-revision-and-duplicate-event-refused` — a stale expected
    revision and a duplicate event id are refused, from one process and from
    two;
  * `aut-2-scopes-imported-from-manifest` — the twelve scopes are read from the
    pinned blob and each text is checked against the hash the manifest declares;
  * `ab-1-verdict-and-waiver-record` — a waiver names one item of one verdict
    and does not carry to another verdict.

The two-process cases are the promise P03, P04, P07 and P12 call `append` for:
a stale revision, a duplicate id and a half-done write cannot land, and a
writer killed inside its transaction leaves the ledger consistent.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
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

# The child process the two-process cases run. It is written into the test's own
# temporary directory, so it imports this checkout's `core` by path and nothing
# else; every mode ends by writing one line into `<ready>.out`.
WORKER = r'''
import os
import sys
import time

sys.path.insert(0, sys.argv[1])

import interfaces as ifc
import ledger

mode, path, ready, go = sys.argv[2:6]
event_id = os.environ["W_EVENT"]
entity = os.environ["W_ENTITY"]
expected = int(os.environ["W_EXPECT"])


def say(text):
    with open(ready + ".out", "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def note():
    return ifc.Event(event_id=event_id, kind="note", entity_type="ticket",
                     entity_id=entity, at="2026-12-21T00:00:00")


def change():
    return ifc.Event(event_id=event_id, kind="state", entity_type="ticket",
                     entity_id=entity, at="2026-12-21T00:00:00",
                     state_from="CODING", state_to="VERIFY")


store = ledger.Ledger.open(path)
conn = store.connection()

if mode == "race":
    open(ready, "w", encoding="utf-8").close()
    deadline = time.time() + 30
    while not os.path.exists(go):
        if time.time() > deadline:
            raise SystemExit("the go file never appeared")
        time.sleep(0.002)
    try:
        store.append(conn, note(), expected)
    except ifc.InterfaceRefused as exc:
        say("refused %s" % exc.code)
    else:
        say("ok")
elif mode == "block":
    conn.execute("BEGIN IMMEDIATE")
    store.append(conn, change(), expected)
    open(ready, "w", encoding="utf-8").close()
    time.sleep(60)
elif mode == "commit":
    store.append(conn, change(), expected)
    open(ready, "w", encoding="utf-8").close()
    time.sleep(60)
else:
    raise SystemExit("unknown mode %r" % mode)
'''


def _event(event_id, **overrides):
    values = {"kind": "state", "entity_type": "ticket", "entity_id": "PROJ-1",
              "at": NOW}
    values.update(overrides)
    return ifc.Event(event_id=event_id, **values)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def make(self, seed=True):
        store = ledger.Ledger.create(self.db, at=NOW)
        self.addCleanup(store.close)
        if seed:
            suite.seed(store)
        return store


# ---------------------------------------------------------------------------
# The acceptance item: a stale revision and a duplicate id are refused.
# ---------------------------------------------------------------------------

class Cas(Base):
    def test_a_duplicate_event_id_is_refused(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("EV-1"), 1)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        # and the log still holds exactly one event
        self.assertEqual([e.event_id for e in store.events("ticket", "PROJ-1")],
                         ["EV-1"])

    def test_a_stale_expected_revision_is_refused(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        store.append(conn, _event("EV-2"), 1)
        for stale in (0, 1, 3):
            with self.subTest(stale=stale):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, _event("EV-s%d" % stale), stale)
                self.assertEqual(caught.exception.code, ifc.STALE_REVISION)
        self.assertEqual(len(store.events("ticket", "PROJ-1")), 2)

    def test_a_second_creation_is_refused_and_logged_under_the_request(self):
        """CARRY (S2-IF round 4): `events_creation_twice`, under the request."""
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1", state_to="PLAN_DRAFT"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event(
                "EV-2", state_to="PLAN_DRAFT", ticket_key="PROJ-1",
                payload={"request_id": "REQ-9"}), 1)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        self.assertIn("events_creation_twice", str(caught.exception))
        # the refusal is a row under the request, not under the ticket
        refusals = [row for row in conn.execute(
            "SELECT entity_type, entity_id, ticket_key, payload FROM events "
            "WHERE kind='refusal'").fetchall()]
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0][0], "request")
        self.assertEqual(refusals[0][1], "REQ-9")
        self.assertIsNone(refusals[0][2])
        self.assertIn("events_creation_twice", refusals[0][3])
        # the ticket's own history holds one event
        self.assertEqual([e.event_id for e in store.events("ticket", "PROJ-1")],
                         ["EV-1"])

    def test_an_illegal_pair_is_refused_before_the_store_is_touched(self):
        """The frozen suite calls `append(None, ...)`: the vocabulary first."""
        store = self.make()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(None, _event("EV-1", state_from="DONE",
                                      state_to="CODING"), 0)
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(None, _event(""), 0)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


# ---------------------------------------------------------------------------
# The frozen contract suite, in implemented mode, against the real ledger.
# ---------------------------------------------------------------------------

class Contract(Base):
    def factory(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-ledger-f-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        store = ledger.Ledger.create(directory / "control.db", at=NOW)
        self.addCleanup(store.close)
        return store

    def test_the_real_ledger_passes_the_frozen_suite(self):
        suite.check_interface(self, "Ledger", impl=self.factory(),
                              expect="implemented", factory=self.factory)

    def test_the_sqlite_double_still_passes_it(self):
        import sqlite_doubles  # test code, the smaller reference
        suite.check_interface(self, "Ledger", impl=sqlite_doubles.SqliteLedger(),
                              expect="implemented",
                              factory=sqlite_doubles.SqliteLedger)

    def test_the_other_interfaces_are_still_stubs(self):
        """Stubs stay for what this package does not own."""
        for name in ("StateService", "LeaseStore", "ReceiptStore",
                     "AuthorityRegister", "TrackerAdapter", "CodeHost"):
            with self.subTest(interface=name):
                suite.check_interface(self, name, impl=ifc.stub(name),
                                      expect="stub")


# ---------------------------------------------------------------------------
# The revision rule (F2): the ledger computes both numbers, for every entity.
# ---------------------------------------------------------------------------

class Revision(Base):
    def test_the_ledger_computes_both_revisions(self):
        store = self.make()
        conn = store.connection()
        supplied = _event("EV-1", revision_before=7, revision_after=9)
        stored = store.append(conn, supplied, 0)
        self.assertEqual((stored.revision_before, stored.revision_after), (0, 1))
        row = conn.execute("SELECT revision_before, revision_after FROM events "
                           "WHERE id='EV-1'").fetchone()
        self.assertEqual(tuple(row), (0, 1))

    def test_a_state_less_event_still_advances_the_revision(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        note = store.append(conn, _event("EV-2", kind="note"), 1)
        self.assertEqual((note.revision_before, note.revision_after), (1, 2))
        self.assertEqual(store.current_revision(conn, "ticket", "PROJ-1"), 2)

    def test_every_entity_counts_on_its_own(self):
        store = self.make()
        conn = store.connection()
        for kind in ("lease", "grant", "hold", "incident", "run", "plan"):
            with self.subTest(entity_type=kind):
                made = store.append(conn, _event(
                    "EV-%s" % kind, entity_type=kind,
                    entity_id="%s:1" % kind), 0)
                self.assertEqual((made.revision_before, made.revision_after),
                                 (0, 1))

    def test_the_ticket_row_mirrors_the_event_revision(self):
        store = self.make()
        conn = store.connection()
        store.advance_ticket(conn, "PROJ-1", "VERIFY", 0, at=NOW)
        self.assertEqual(conn.execute(
            "SELECT state, revision FROM tickets WHERE key='PROJ-1'"
        ).fetchone()[:], ("VERIFY", 1))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.advance_ticket(conn, "PROJ-1", "REVIEW", 0, at=NOW)
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)
        store.advance_ticket(conn, "PROJ-1", "REVIEW", 1, at=NOW)
        self.assertEqual(store.current_revision(conn, "ticket", "PROJ-1"), 2)


# ---------------------------------------------------------------------------
# The chain: computed, never supplied; a changed byte is refused.
# ---------------------------------------------------------------------------

class Chain(Base):
    def test_the_chain_links_every_event(self):
        store = self.make()
        conn = store.connection()
        for number in range(1, 5):
            store.append(conn, _event("EV-%d" % number), number - 1)
        rows = conn.execute("SELECT id, prev_hash, chain_hash FROM events "
                            "ORDER BY seq").fetchall()
        self.assertIsNone(rows[0][1])
        for previous, row in zip(rows, rows[1:]):
            self.assertEqual(row[1], previous[2])
        seq, head = store.chain_head(conn)
        self.assertEqual((seq, head), (4, rows[-1][2]))
        self.assertTrue(store.verify_chain(conn))

    def test_a_changed_hash_is_refused(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        store.append(conn, _event("EV-2"), 1)
        # a chain that does not recompute is refused. The update guards are
        # lifted for one statement only, to write the doctored hash a rewrite
        # would leave; the check is what must notice.
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("DROP TRIGGER events_guard_upd")
        conn.execute("UPDATE events SET chain_hash=? WHERE id='EV-2'",
                     ("0" * 64,))
        with self.assertRaises(ifc.InterfaceRefused):
            store.verify_chain(conn)

    def test_the_empty_store_has_a_zero_head(self):
        store = self.make()
        self.assertEqual(store.chain_head(store.connection()),
                         (0, ledger.EMPTY_HEAD))


# ---------------------------------------------------------------------------
# The guards, on every verb, through the shipped connection.
# ---------------------------------------------------------------------------

class Guard(Base):
    def test_the_append_path_opens_through_the_shipped_function(self):
        for name in ("ledger.py",):
            text = (ROOT / "core" / name).read_text(encoding="utf-8")
            with self.subTest(module=name):
                self.assertNotIn("sqlite3.connect", text,
                                 f"{name} makes a connection of its own")

    def test_the_append_path_cannot_rewrite_an_event(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET payload='x' WHERE id='EV-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM events WHERE id='EV-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR REPLACE INTO events(id, seq, at, kind, "
                         "entity_type, entity_id) VALUES('EV-1', 1, 't', "
                         "'note', 'ticket', 'PROJ-1')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR IGNORE INTO events(id, seq, at, kind, "
                         "entity_type, entity_id) VALUES('EV-1', 1, 't', "
                         "'note', 'ticket', 'PROJ-1')")
        self.assertEqual(len(store.events("ticket", "PROJ-1")), 1)

    def test_insert_or_ignore_does_not_make_append_idempotent(self):
        """`INSERT OR IGNORE` is not a way to repeat a write on a guard table."""
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("EV-1"), 1)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)


# ---------------------------------------------------------------------------
# Two processes. This is the promise P03, P04, P07 and P12 rely on.
# ---------------------------------------------------------------------------

class TwoProcess(Base):
    def setUp(self):
        super().setUp()
        self.worker = self.tmp / "worker.py"
        self.worker.write_text(WORKER, encoding="utf-8")

    def spawn(self, mode, event_id, entity="PROJ-1", expected=0, ready=None,
              go=None):
        ready = Path(ready or self.tmp / ("ready-%s-%s" % (mode, event_id)))
        env = dict(os.environ)
        env.update({"W_EVENT": event_id, "W_ENTITY": entity,
                    "W_EXPECT": str(expected)})
        process = subprocess.Popen(
            [sys.executable, str(self.worker), str(ROOT / "core"), mode,
             str(self.db), str(ready), str(go or "")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(self.tmp))
        return process, ready

    def wait_for(self, path, timeout=30.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if path.exists():
                return True
            time.sleep(0.01)
        return False

    def outcome(self, ready, timeout=30.0):
        out = Path(str(ready) + ".out")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if out.exists() and out.read_text(encoding="utf-8").strip():
                return out.read_text(encoding="utf-8").strip()
            time.sleep(0.01)
        raise AssertionError(f"no outcome in {out}: "
                             f"{out.read_text() if out.exists() else 'no file'}")

    def reap(self, process, timeout=20):
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        return stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")

    def test_a_stale_revision_cannot_land_from_two_processes(self):
        store = self.make()
        go = self.tmp / "go"
        first, first_ready = self.spawn("race", "EV-A", ready=self.tmp / "a",
                                        go=go)
        second, second_ready = self.spawn("race", "EV-B", ready=self.tmp / "b",
                                          go=go)
        self.assertTrue(self.wait_for(self.tmp / "a"), "worker a never started")
        self.assertTrue(self.wait_for(self.tmp / "b"), "worker b never started")
        go.write_text("go", encoding="utf-8")
        outcomes = [self.outcome(first_ready), self.outcome(second_ready)]
        self.reap(first)
        self.reap(second)
        self.assertEqual(sorted(outcomes), ["ok", "refused stale_revision"],
                         f"both processes appended: {outcomes}")
        conn = store.connection()
        self.assertEqual(len(store.events("ticket", "PROJ-1")), 1)
        self.assertTrue(store.verify_chain(conn))

    def test_a_duplicate_event_id_cannot_land_from_two_processes(self):
        store = self.make()
        go = self.tmp / "go"
        first, first_ready = self.spawn("race", "EV-SAME", ready=self.tmp / "a",
                                        go=go)
        second, second_ready = self.spawn("race", "EV-SAME",
                                          ready=self.tmp / "b", go=go)
        self.assertTrue(self.wait_for(self.tmp / "a"), "worker a never started")
        self.assertTrue(self.wait_for(self.tmp / "b"), "worker b never started")
        go.write_text("go", encoding="utf-8")
        outcomes = [self.outcome(first_ready), self.outcome(second_ready)]
        self.reap(first)
        self.reap(second)
        self.assertEqual(sorted(outcomes), ["ok", "refused duplicate_event"],
                         f"both processes wrote one id: {outcomes}")
        conn = store.connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE "
                                      "id='EV-SAME'").fetchone()[0], 1)

    def test_a_half_write_is_invisible_and_a_kill_leaves_it_invisible(self):
        store = self.make()
        ready = self.tmp / "ready"
        process, _ = self.spawn("block", "EV-KILL", ready=ready)
        self.assertTrue(self.wait_for(ready), "the writer never reached its write")
        conn = store.connection()
        self.assertEqual(store.events("ticket", "PROJ-1"), [],
                         "an uncommitted event was visible to another process")
        process.kill()
        self.reap(process)
        deadline = time.time() + 10
        while time.time() < deadline:
            if store.events("ticket", "PROJ-1") == []:
                break
            time.sleep(0.01)
        self.assertEqual(store.events("ticket", "PROJ-1"), [],
                         "the killed writer's half write survived")
        schema.verify(conn)
        self.assertTrue(store.verify_chain(conn))

    def test_a_killed_writer_leaves_the_ledger_consistent(self):
        store = self.make()
        ready = self.tmp / "ready"
        process, _ = self.spawn("block", "EV-KILL", ready=ready)
        self.assertTrue(self.wait_for(ready), "the writer never reached its write")
        process.kill()
        self.reap(process)
        conn = store.connection()
        schema.verify(conn)
        self.assertTrue(store.verify_chain(conn))
        # the true revision is still 0, and exactly one write can take it
        self.assertEqual(store.current_revision(conn, "ticket", "PROJ-1"), 0)
        store.append(conn, _event("EV-AFTER", kind="note"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("EV-SECOND", kind="note"), 0)
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)
        self.assertEqual([e.event_id for e in store.events("ticket", "PROJ-1")],
                         ["EV-AFTER"])
        self.assertTrue(store.verify_chain(conn))

    def test_a_committed_write_survives_the_kill_exactly_once(self):
        store = self.make()
        ready = self.tmp / "ready"
        process, _ = self.spawn("commit", "EV-DONE", ready=ready)
        self.assertTrue(self.wait_for(ready), "the writer never committed")
        process.kill()
        self.reap(process)
        conn = store.connection()
        self.assertEqual([e.event_id for e in store.events("ticket", "PROJ-1")],
                         ["EV-DONE"])
        self.assertTrue(store.verify_chain(conn))
        self.assertEqual(store.current_revision(conn, "ticket", "PROJ-1"), 1,
                         "a committed write is there exactly once")
        store.append(conn, _event("EV-NEXT", kind="note"), 1)

    def test_a_caller_transaction_composes_and_rolls_back(self):
        """`append` + the caller's own write: one transaction, both or neither."""
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        store.append(conn, _event("EV-1", kind="state", state_from="CODING",
                                  state_to="VERIFY"), 0)
        conn.execute("UPDATE tickets SET state='VERIFY', revision=1 "
                     "WHERE key='PROJ-1'")
        conn.execute("ROLLBACK")
        self.assertEqual(store.events("ticket", "PROJ-1"), [])
        self.assertEqual(conn.execute("SELECT state, revision FROM tickets "
                                      "WHERE key='PROJ-1'").fetchone()[:],
                         ("CODING", 0))
        # and the same pair committed lands together
        conn.execute("BEGIN IMMEDIATE")
        store.append(conn, _event("EV-1", kind="state", state_from="CODING",
                                  state_to="VERIFY"), 0)
        conn.execute("UPDATE tickets SET state='VERIFY', revision=1 "
                     "WHERE key='PROJ-1'")
        conn.execute("COMMIT")
        self.assertEqual(len(store.events("ticket", "PROJ-1")), 1)
        self.assertEqual(conn.execute("SELECT state FROM tickets WHERE "
                                      "key='PROJ-1'").fetchone()[0], "VERIFY")


# ---------------------------------------------------------------------------
# The acceptance item: the twelve scopes come from the pinned blob.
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
    """The committed G0 manifest and its scope texts, as the host would serve."""
    manifest = (ROOT / MANIFEST).read_bytes()
    parsed = json.loads(manifest.decode("utf-8"))
    blobs = {MANIFEST: manifest}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if scope is not None:
        blobs = scope(blobs)
    return blobs


class Manifest(Base):
    def import_from(self, blobs, sha="a" * 40, pusher="the-owner", ref="main"):
        store = self.make()
        return store, store.import_manifest(
            store.connection(), ReplyHost(sha, blobs), "dachent/model_proctor",
            ref, sha, pusher=pusher, at=NOW)

    def test_the_twelve_scopes_come_from_the_pinned_blob(self):
        store, record = self.import_from(repo_blobs())
        self.assertEqual(record.scope_count, 12)
        self.assertEqual(sorted(record.scopes), [
            "S-IMP", "S-PLN", "S10", "S1a", "S1b", "S2", "S4", "S5", "S6",
            "S7a", "S7b", "S8"])
        self.assertEqual(record.ruling_count, 9)
        row = store.connection().execute(
            "SELECT repo, ref, sha, pusher, pusher_recorded, scope_count, "
            "ruling_count FROM g0_manifest").fetchone()
        self.assertEqual(tuple(row), ("dachent/model_proctor", "main", "a" * 40,
                                      "the-owner", 1, 12, 9))
        # a CRLF checkout and an LF one give one hash for a scope
        text = (ROOT / "docs/g0/scopes/S2.md").read_bytes()
        self.assertEqual(ledger.text_hash(text),
                         ledger.text_hash(text.replace(b"\r\n", b"\n")))
        self.assertEqual(record.scopes["S2"], ledger.text_hash(text))

    def test_a_scope_with_one_changed_byte_is_refused(self):
        def change(blobs):
            raw = blobs["docs/g0/scopes/S2.md"]
            return dict(blobs, **{"docs/g0/scopes/S2.md":
                                  raw.replace(b"# S2", b"# S3", 1)})
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.import_from(repo_blobs(change))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("S2", str(caught.exception))

    def test_a_blob_with_eleven_scopes_is_refused(self):
        def drop(blobs):
            parsed = json.loads(blobs[MANIFEST].decode("utf-8"))
            parsed["scopes"] = parsed["scopes"][:-1]
            return dict(blobs, **{MANIFEST: json.dumps(parsed).encode("utf-8")})
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.import_from(repo_blobs(drop))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_an_unknown_revision_is_refused(self):
        store = self.make()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.import_manifest(store.connection(),
                                  ReplyHost("b" * 40, repo_blobs()),
                                  "dachent/model_proctor", "main", "c" * 40,
                                  at=NOW)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_an_unknown_pusher_is_recorded_as_unknown(self):
        store, record = self.import_from(repo_blobs(), pusher=None)
        self.assertFalse(record.pusher_recorded)
        self.assertEqual(store.connection().execute(
            "SELECT pusher_recorded FROM g0_manifest").fetchone()[0], 0)


# ---------------------------------------------------------------------------
# The acceptance item: a waiver names its item and does not transfer.
# ---------------------------------------------------------------------------

class Verdict(Base):
    def verdict(self, store, conn, verdict_id, sprint, tree, verdict="FAIL"):
        store.record_ab_run(conn, "A-" + verdict_id, "A", tree, "m" * 64,
                            sprint=sprint, at=NOW, status="complete")
        store.record_ab_run(conn, "B-" + verdict_id, "B", tree + "b", "m" * 64,
                            sprint=sprint, at=NOW, status="complete")
        store.record_verdict(conn, verdict_id, sprint, "A-" + verdict_id, tree,
                             verdict, compared_paths=["tests/a", "tests/b"],
                             b_run="B-" + verdict_id, b_tree_sha=tree + "b",
                             at=NOW,
                             items=[("%s-tests/a" % verdict_id, "tests/a",
                                     "changed"),
                                    ("%s-tests/b" % verdict_id, "tests/b",
                                     "changed")])

    def test_a_waiver_names_its_item_and_is_not_transferable(self):
        store = self.make()
        conn = store.connection()
        self.verdict(store, conn, "V-1", "s1", "1" * 40)
        self.verdict(store, conn, "V-2", "s2", "2" * 40)
        # an item the verdict does not have is refused: a waiver names an item
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.waiver(conn, "W-1", "V-1", "tests/zzz", "C-77",
                         "measured elsewhere", at=NOW)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        # an owner source id is required
        with self.assertRaises(ifc.InterfaceRefused):
            store.waiver(conn, "W-1", "V-1", "tests/a", "", "text", at=NOW)
        made = store.waiver(conn, "W-1", "V-1", "tests/a", "C-77",
                            "the owner's waiver", at=NOW)
        self.assertEqual((made.item, made.transferable), ("tests/a", 0))
        # the same path in another sprint's verdict has no waiver
        self.assertIsNone(store.waiver_for(conn, "V-2", "tests/a"))
        self.assertEqual(store.waiver_for(conn, "V-1", "tests/a").waiver_id,
                         "W-1")
        # and it is not made transferable by an update
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE waivers SET transferable=1 WHERE id='W-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM waivers WHERE id='W-1'")


# ---------------------------------------------------------------------------
# The row writers this package owns.
# ---------------------------------------------------------------------------

class Rows(Base):
    def test_the_plan_digest_is_the_published_one(self):
        store = self.make()
        conn = store.connection()
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"))
        store.record_plan(conn, "PLAN-1", "PROJ-1", "ticket:PROJ-1:plan",
                          "d" * 64, state="DRAFT", at=NOW)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a draft is not a published plan")
        store.record_plan(conn, "PLAN-2", "PROJ-1", "ticket:PROJ-1:plan",
                          "e" * 64, state="VERIFIED", at=NOW)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a verified plan with no council pass is not approved")
        # PLN-2: the PASS must be for exactly this artifact
        store.record_plan_round(conn, "RND-1", "PLAN-2", 1, "e" * 64,
                                "PASS", 2)
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "e" * 64)

    def test_a_plan_locator_moves_only_on_the_step_to_published(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "PLAN-1", "PROJ-1", "ticket:PROJ-1:draft",
                          "d" * 64, state="DRAFT", at=NOW)
        # the plan is published somewhere the drafter did not know: the step
        # that publishes it is the one step that can set the locator
        store.advance_plan(conn, "PLAN-1", "PUBLISHED", 1, at=NOW,
                           locator="tracker:PROJ-1/comment/9")
        row = conn.execute("SELECT state, locator, published_at FROM plans "
                           "WHERE id='PLAN-1'").fetchone()
        self.assertEqual(tuple(row),
                         ("PUBLISHED", "tracker:PROJ-1/comment/9", NOW))
        store.advance_plan(conn, "PLAN-1", "VERIFIED", 2, at=NOW)
        self.assertEqual(conn.execute("SELECT locator FROM plans WHERE "
                                      "id='PLAN-1'").fetchone()[0],
                         "tracker:PROJ-1/comment/9",
                         "no later step clears or moves the locator")
        # a locator on any other step is refused, and changes nothing
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.advance_plan(conn, "PLAN-1", "DRAFT", 3, at=NOW,
                               locator="tracker:PROJ-1/comment/10")
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        with self.assertRaises(ifc.InterfaceRefused):
            store.advance_plan(conn, "PLAN-1", "SUPERSEDED", 3, at=NOW,
                               locator="   ")
        self.assertEqual(conn.execute("SELECT locator FROM plans WHERE "
                                      "id='PLAN-1'").fetchone()[0],
                         "tracker:PROJ-1/comment/9")

    def test_a_plan_round_records_its_verdict_and_hash(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "PLAN-1", "PROJ-1", "loc", "d" * 64,
                          state="PUBLISHED", at=NOW)
        store.record_plan_round(conn, "RND-1", "PLAN-1", 1, "f" * 64, "PASS", 2,
                                at=NOW)
        row = conn.execute("SELECT verdict, reviewer_count, artifact_hash FROM "
                           "plan_rounds WHERE id='RND-1'").fetchone()
        self.assertEqual(tuple(row), ("PASS", 2, "f" * 64))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_plan_round(conn, "RND-2", "PLAN-1", 1, "f" * 64,
                                    "FAIL", 2, at=NOW)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_plan_round(conn, "RND-3", "PLAN-1", 2, "f" * 64,
                                    "PASSED", 2, at=NOW)

    def test_a_run_and_its_attempts(self):
        store = self.make()
        conn = store.connection()
        store.open_run(conn, "RUN-1", "PROJ-1", at=NOW)
        store.advance_run(conn, "RUN-1", "ACTIVE", 1, at=NOW)
        store.record_attempt(conn, "ATT-1", "RUN-1", 1, "OPEN", at=NOW)
        store.record_attempt(conn, "ATT-2", "RUN-1", 2, "OPEN", at=NOW)
        store.advance_attempt(conn, "ATT-2", "COMPLETE", 1, at=NOW)
        self.assertEqual(conn.execute("SELECT state, revision FROM runs WHERE "
                                      "id='RUN-1'").fetchone()[:],
                         ("ACTIVE", 2),
                         "the run's own revision mirrors its last event")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                         2)
        self.assertEqual([e.event_id for e in store.events("run", "RUN-1")],
                         ["run:RUN-1:create:1", "run:RUN-1:ACTIVE:2"])

    def test_a_mission_is_created_once(self):
        store = self.make()
        conn = store.connection()
        store.create_mission(conn, "M-1", "the first mission", at=NOW)
        store.advance_mission(conn, "M-1", "ACTIVE", 1, at=NOW)
        self.assertEqual(conn.execute("SELECT state FROM missions WHERE "
                                      "id='M-1'").fetchone()[0], "ACTIVE")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.create_mission(conn, "M-1", "again", at=NOW)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_ticket_is_created_with_its_first_event(self):
        store = self.make()
        conn = store.connection()
        store.create_ticket(conn, "PROJ-2", "a new ticket", at=NOW)
        self.assertEqual(conn.execute("SELECT state, revision FROM tickets "
                                      "WHERE key='PROJ-2'").fetchone()[:],
                         ("PLAN_DRAFT", 1))
        self.assertEqual([e.revision_after for e in
                          store.events("ticket", "PROJ-2")], [1])
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.create_ticket(conn, "PROJ-2", "again", at=NOW)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)


# ---------------------------------------------------------------------------
# The carried defects this package cannot fix in a frozen file.
# ---------------------------------------------------------------------------

class PublicUnit(Base):
    """`Ledger.unit` is the transaction unit the other packages write in."""

    def test_the_public_name_is_the_same_unit(self):
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ifc.InterfaceRefused):
            with store.unit(conn):
                store.create_mission(conn, "M-1", "a mission")
                store.create_mission(conn, "M-1", "a mission")
        conn.execute("COMMIT")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM missions WHERE id='M-1'").fetchone()[0], 0,
            "the unit did not roll the whole refused unit back")

    def test_the_public_name_runs_a_call_and_returns_it(self):
        store = self.make()
        conn = store.connection()
        made = store.unit(conn, lambda: store.create_mission(conn, "M-2", "x"))
        self.assertTrue(made.event_id)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM missions WHERE "
                                      "id='M-2'").fetchone()[0], 1)
        self.assertFalse(conn.in_transaction)

    def test_the_unit_refuses_a_closed_connection(self):
        store = self.make()
        conn = store.connection()
        store.close()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.unit(conn, lambda: None)
        self.assertIn(caught.exception.code, ifc.CODES)


class CarriedGaps(Base):
    """The two carried defects, turned round by S2-IF-2 (PR #151).

    Round 4 of S2-IF carried them as gaps pinned by a test; `fcbdea0` closed
    both, so the tests now assert the rule and would fail if either returned.
    """

    def consumed_grant(self, conn):
        """G-1 is consumed (guarded); G-2 is live and is the row an update moves."""
        for grant_id, source in (("G-1", "C-1"), ("G-2", "C-2")):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES(?, 'merge', 'active', "
                         "?, 'owner_comment', 't')", (grant_id, source))
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00', "
                     "consumed_event_id='E' WHERE id='G-1'")

    def test_update_or_replace_cannot_evict_a_guarded_row_on_any_connection(self):
        store = self.make()
        shipped = store.connection()
        self.consumed_grant(shipped)
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            shipped.execute("UPDATE OR REPLACE grants SET id='G-1' WHERE id='G-2'")
        self.assertIn("grant_already_consumed", str(caught.exception))
        self.assertEqual(shipped.execute(
            "SELECT consumed_at FROM grants WHERE id='G-1'").fetchone()[0],
            "2026-12-21T00:00:00")
        # the UPDATE key guard is what holds on a connection without recursive
        # triggers too: the bare one refuses the same statement
        bare = sqlite3.connect(str(self.db), isolation_level=None)
        self.addCleanup(bare.close)
        with self.assertRaises(sqlite3.IntegrityError):
            bare.execute("UPDATE OR REPLACE grants SET id='G-1' WHERE id='G-2'")
        self.assertEqual(bare.execute(
            "SELECT consumed_at FROM grants WHERE id='G-1'").fetchone()[0],
            "2026-12-21T00:00:00")

    def test_the_expected_schema_cache_key_includes_content(self):
        original = schema.CONTROL_MIGRATIONS
        changed = tuple(schema.Migration(
            migration.version, migration.name,
            tuple(statement.replace("CREATE TABLE events (",
                                    "CREATE TABLE events ( -- moved", 1)
                  for statement in migration.statements))
            for migration in original)
        self.assertNotEqual(original[0].statements, changed[0].statements)
        try:
            first = schema.expected_signature(original)
            second = schema.expected_signature(changed)
        finally:
            schema._GOLDEN.clear()
        self.assertNotEqual(first, second,
                            "two migration sets with different SQL share one "
                            "expected signature: the cache key ignores content")
        self.assertIn(("table", "events"), first)
