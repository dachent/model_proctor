#!/usr/bin/env python3
"""Receipts on `control.db` (LED-3): the record, the tree, the hash, the failures.

What is proved here, and by which test (the names docs/steps/S2.md fixes):

  * `Tree.test_a_receipt_for_another_tree_is_rejected` — a receipt is for the
    tree the governor saw and for the tree the ledger holds; another tree is
    refused, and so is a row that disagrees with its own ledger event.
  * `Shape.test_a_multi_ticket_receipt_is_refused` — one receipt names one
    ticket key, so the 17-ticket receipt of the December lessons is refused.
  * `Spool.test_a_request_supplying_a_result_is_refused` — a request written
    through the shipped spool writer can ask for a receipt and never supply one.
  * `Evidence.test_a_missing_field_is_refused` — every evidence field is
    required; a store may not fill one in.
  * `Hash.test_crlf_and_lf_agree` — two clones, one with `core.autocrlf=true`
    and one with `false`, give **one** git tree id for one commit, and a
    receipt for it covers both.
  * `Hash.test_one_changed_byte_changes_the_hash` — one committed byte, one
    rename, one added file or one changed mode is another tree id.

Round 2 adds what the review of `d025fe3` showed was not covered: the single
row-and-event check (`Coupling.*`), git's own tree ids instead of a hash of ours
(`Hash.*`), the origin and issuer rules (`Origin.*`), the transaction and error
paths a mutant can drop (`Runtime.*`), and no raw errors for text a store cannot
hold (`Evidence.*`).

Every store is a real `control.db` in a temporary directory, opened through
`state_schema.open_control` by `ledger.Ledger`; the git repositories are
temporary too. No test writes under a governor root and none touches this
machine's loop or gate state.

Run: python -m unittest discover -s core/tests -v
"""
import atexit
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import receipt_store  # noqa: E402
import state_schema  # noqa: E402
import state_service as svc  # noqa: E402
import sweeper  # noqa: E402

NOW = "2026-12-21T00:00:00"
TICKET = contract_suite.SEED_TICKET
ROW_COLUMNS = receipt_store.ROW_COLUMNS


_SEEDED = {}


def seeded_store():
    """A prepared `control.db` with the contract seed, built once per process."""
    if "path" not in _SEEDED:
        directory = Path(tempfile.mkdtemp(prefix="bvh-receipt-tpl-"))
        _SEEDED["directory"] = directory
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        bootstrap = ledger_mod.Ledger.create(path, at=NOW)
        try:
            contract_suite.seed(bootstrap)
        finally:
            bootstrap.close()
        _SEEDED["path"] = path
    return _SEEDED["path"]



class Base(unittest.TestCase):
    """One real store per test, the contract seed in it, one store object."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-receipt-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        # one prepared store per process, copied per test: the migrations are
        # the slow part and every test wants the same starting point
        shutil.copyfile(seeded_store(), self.path)
        self.ledger = ledger_mod.Ledger.open(self.path)
        self.addCleanup(self.ledger.close)
        self.store = receipt_store.ReceiptStore(self.ledger)

    # -- fixtures ---------------------------------------------------------
    def receipt(self, **overrides):
        values = {
            "receipt_id": "R-1", "ticket_key": TICKET,
            "acceptance_item": "row 16", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "tree", "observed_tree_hash": "tree",
            "terminal_status": "passed", "verified_tree": "tree",
            "issued_by": "governor", "issued_at": NOW,
            "usage_state": "unknown", "evidence_hash": "ev",
        }
        values.update(overrides)
        return ifc.Receipt(**values)

    def counts(self):
        conn = self.ledger.connection()
        rows = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='receipt'").fetchone()[0]
        return rows, events

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def write_row_directly(self, receipt_id, tree, terminal_status="failed",
                           **overrides):
        """A row written behind the store's back, consistent unless asked not."""
        values = {
            "id": receipt_id, "ticket_key": TICKET, "run_id": None,
            "acceptance_item": "row 16", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": tree, "observed_tree_hash": tree,
            "terminal_status": terminal_status, "verified_tree": tree,
            "usage_id": None, "usage_state": "unknown",
            "issued_by": "governor", "issued_at": NOW,
        }
        values.update(overrides)
        values.setdefault(
            "evidence_hash",
            receipt_store.values_hash({name: values[name]
                                       for name in receipt_store.HASH_COLUMNS}))
        self._insert(values)
        return values

    def write_event_directly(self, receipt_id, kind="receipt",
                             evidence_hash=None, payload=None):
        """One event under a receipt id, at the seq the ledger itself would use."""
        conn = self.ledger.connection()
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events"
                           ).fetchone()[0]
        conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "payload, evidence_hash) VALUES(?, ?, ?, ?, 'receipt', ?, ?, ?)",
            ("EV-%d" % seq, seq, NOW, kind, receipt_id,
             json.dumps(payload) if payload is not None else "{}",
             evidence_hash))
        return "EV-%d" % seq

    def _insert(self, values):
        self.ledger.connection().execute(
            "INSERT INTO receipts(%s) VALUES(%s)"
            % (", ".join(ROW_COLUMNS), ", ".join("?" * len(ROW_COLUMNS))),
            tuple(values[name] for name in ROW_COLUMNS))

    def payload_for(self, values):
        """The payload a store-written event carries for one row."""
        payload = {name: values[column]
                   for name, column in receipt_store.PAYLOAD_FIELDS}
        payload["evidence_hash"] = values["evidence_hash"]
        return payload


# ---------------------------------------------------------------------------
# 5 #16: a receipt for another tree is rejected.
# ---------------------------------------------------------------------------

class Tree(Base):
    def test_a_receipt_for_another_tree_is_rejected(self):
        issued = self.store.issue(self.receipt(tree_hash="tree-a",
                                              observed_tree_hash="tree-a",
                                              verified_tree="tree-a"))
        self.assertIsInstance(issued, ifc.Receipt)
        self.assertEqual(issued.tree_hash, "tree-a")
        self.assertEqual(issued.observed_tree_hash, "tree-a")

        # the tree it is for: found; any other tree: refused
        self.assertEqual(
            self.store.validate("R-1", "tree-a").receipt_id, "R-1")
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH,
                           self.store.validate, "R-1", "tree-b")

        # a receipt is for the tree the governor saw
        self.assertRefused(
            ifc.RECEIPT_TREE_MISMATCH, self.store.issue,
            self.receipt(receipt_id="R-2", tree_hash="tree-a",
                         observed_tree_hash="tree-b", verified_tree="tree-a"))
        # a passed receipt verifies the tree it names
        self.assertRefused(
            ifc.RECEIPT_TREE_MISMATCH, self.store.issue,
            self.receipt(receipt_id="R-3", verified_tree="tree-b"))

        # and none of the refusals wrote anything
        self.assertEqual(self.counts(), (1, 1))

    def test_a_row_that_disagrees_with_its_ledger_event_is_rejected(self):
        """The tree in the ledger is the authority, not the row's own column."""
        # clean twin: a failed receipt whose row and event agree validates
        good = self.store.issue(self.receipt(
            receipt_id="R-GOOD", terminal_status="failed",
            verified_tree="tree-b"))
        self.assertEqual(self.store.validate(good.receipt_id,
                                             "tree").receipt_id, "R-GOOD")

        # a row that says one tree and an event that holds another
        values = self.write_row_directly("R-SNEAK", "tree-a")
        self.write_event_directly("R-SNEAK", evidence_hash="tree-b",
                                  payload=self.payload_for(values))
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     self.store.validate, "R-SNEAK", "tree-a")
        self.assertIn("R-SNEAK", str(refused))
        self.assertIn("another tree", str(refused))

        # a row with no ledger event at all is not a receipt
        self.write_row_directly("R-ORPHAN", "tree-c")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.validate, "R-ORPHAN", "tree-c")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.read, "R-ORPHAN")

        # an event that cannot be read is unknown, never "the same tree"
        self.write_row_directly("R-GARBLED", "tree-d")
        conn = self.ledger.connection()
        conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "payload, evidence_hash) VALUES(?, ?, ?, 'receipt', 'receipt', ?, "
            "?, ?)",
            ("EV-garbled", 10001, NOW, "R-GARBLED", "{not json", "tree-d"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.validate, "R-GARBLED", "tree-d")


# ---------------------------------------------------------------------------
# 5 #23: one ticket key per receipt; the 17-ticket receipt is refused.
# ---------------------------------------------------------------------------

class Shape(Base):
    def test_a_multi_ticket_receipt_is_refused(self):
        seventeen = ", ".join("K-%02d" % number for number in range(1, 18))
        self.assertEqual(len(seventeen.split(",")), 17)
        refused = self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(ticket_key=seventeen))
        self.assertIn("one tracker key", str(refused))

        for joined in (" ".join(["PROJ-1", "PROJ-2"]),
                       "\n".join(["PROJ-1", "PROJ-2"]),
                       "PROJ-1,PROJ-2"):
            with self.subTest(joined=joined):
                self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                                   self.receipt(receipt_id="R-M",
                                                ticket_key=joined))
        self.assertEqual(self.counts(), (0, 0))

        # clean twin: one real key passes, an unknown one is refused
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(receipt_id="R-U",
                                        ticket_key="PROJ-404"))
        self.assertIsInstance(
            self.store.issue(self.receipt(receipt_id="R-OK")), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_receipt_uses_unknown_usage_not_zero(self):
        """GOV-5, the receipt's side: a missing reading is unknown, never 0."""
        stored = self.store.issue(self.receipt(receipt_id="R-UNK",
                                              acceptance_item="row 1"))
        self.assertEqual(stored.usage_state, "unknown")
        self.assertIsNone(stored.usage_id)

        refused = self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(receipt_id="R-REP", acceptance_item="row 2",
                         usage_state="reported"))
        self.assertIn("usage_id", str(refused))
        self.assertIn("reported in", str(refused))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(receipt_id="R-ZERO",
                                        acceptance_item="row 3",
                                        usage_state="zero"))

        reported = self.store.issue(self.receipt(
            receipt_id="R-USED", acceptance_item="row 4",
            usage_state="reported", usage_id="U-1"))
        self.assertEqual(reported.usage_state, "reported")
        self.assertEqual(reported.usage_id, "U-1")


# ---------------------------------------------------------------------------
# 5.1 R087 / R11: every evidence field is required, and no raw errors.
# ---------------------------------------------------------------------------

class Evidence(Base):
    def test_a_missing_field_is_refused(self):
        for index, field in enumerate(sorted(ifc.Receipt.EVIDENCE_FIELDS)):
            with self.subTest(field=field, empty="none"):
                refused = self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(receipt_id="R-%d" % index, **{field: ""}))
                self.assertIn(field, str(refused))
            with self.subTest(field=field, empty="whitespace"):
                self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(receipt_id="R-w%d" % index, **{field: "  "}))
        self.assertEqual(self.counts(), (0, 0))

        # clean twin: the complete receipt is stored, once
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_field_that_is_not_text_or_not_in_its_list_is_refused(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(artifact_hash=5))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(provider_kind="pigeon"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(provider_kind=["session"]))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(terminal_status="maybe"))
        self.assertEqual(self.counts(), (0, 0))

    def test_text_a_store_cannot_hold_is_refused_not_raised(self):
        """A lone surrogate or a NUL is a refusal, never an encode error."""
        attempts = [
            self.receipt(receipt_id="a\ud800"),
            self.receipt(receipt_id="a\x00b"),
            self.receipt(receipt_id="R-s1", run_id="\ud800"),
            self.receipt(receipt_id="R-s2", usage_id="u\ud800"),
            self.receipt(receipt_id="R-s3", ticket_key="PROJ\ud800"),
        ]
        for index, receipt in enumerate(attempts):
            with self.subTest(attempt=index):
                self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                                   receipt)
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read, "r\ud800")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.validate,
                           "R-1", "t\ud800")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.validate,
                           "R-1", "t\x00")
        self.assertEqual(self.counts(), (0, 0))

    def test_a_usage_or_run_id_that_is_not_text_is_refused(self):
        self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(usage_state="reported", usage_id=5))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(usage_state=7))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(run_id=[1]))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(usage_id=5))
        self.assertEqual(self.counts(), (0, 0))

    def test_a_path_a_file_call_cannot_hold_is_refused_not_raised(self):
        for path in ("a\x00b", "a\ud800b", 5, None):
            with self.subTest(path=repr(path)):
                self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                   receipt_store.file_hash, path)
                self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                   receipt_store.exact_hash, object())
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_id,
                           self.dir / "a\x00b")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           receipt_store.tracked_file_hash,
                           self.dir, "HEAD", "a\x00b")

    def test_an_absent_receipt_is_refused_not_none(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read,
                           "no-such-receipt")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.read, "")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.validate, "R-1", "")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.validate, "", "t")


# ---------------------------------------------------------------------------
# LED-3 R11: a spool request can ask for a receipt, never supply one.
# ---------------------------------------------------------------------------

class Spool(Base):
    def test_a_request_supplying_a_result_is_refused(self):
        payload = {
            "receipt_id": "R-SPOOL", "ticket_key": TICKET,
            "acceptance_item": "row 23", "assignment_id": "A-9",
            "provider_kind": "session", "provider_id": "sid-9",
            "origin": "spool", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "spool-tree", "observed_tree_hash": "spool-tree",
            "terminal_status": "passed", "verified_tree": "spool-tree",
            "issued_by": "governor", "issued_at": NOW,
            "usage_state": "unknown",
        }
        spool = self.dir / "spool"
        request = ifc.StateRequest(
            request_id="REQ-RECEIPT", sid="sid-1", verb="receipt",
            register_revision=1, ticket_key=TICKET,
            payload={"receipt": payload})
        written = svc.write_request(spool, request, at=NOW)
        self.assertTrue(written.is_file())
        back = svc.read_request(written)
        supplied = back.payload["receipt"]
        self.assertEqual(supplied["origin"], "spool")

        self.assertRefused(ifc.RECEIPT_SPOOL_SUPPLIED, self.store.issue,
                           ifc.Receipt(**supplied))
        self.assertEqual(self.counts(), (0, 0))

        # The store cannot tell a governor from a process that says it is one:
        # this payload relabelled is stored, and that is not a control. What
        # stops an agent is that it cannot open the store (S1a's path rule and
        # its direct-write probe, S7a's runtime, 3.4's D3 row); the issuer rule
        # in Origin only refuses a lane that names itself.
        stored = self.store.issue(ifc.Receipt(**dict(supplied,
                                                     origin="governor")))
        self.assertEqual(stored.origin, "governor")
        self.assertEqual(self.counts(), (1, 1))


class Origin(Base):
    def test_an_unknown_origin_is_refused(self):
        for origin in ("somewhere", "Spool", " spool", "spool "):
            with self.subTest(origin=origin):
                self.assertRefused(ifc.RECEIPT_ORIGIN_UNKNOWN,
                                   self.store.issue,
                                   self.receipt(origin=origin))
        self.assertEqual(self.counts(), (0, 0))

    def test_an_issuer_that_is_not_the_governor_is_refused(self):
        """An origin is declared by the caller; its issuer must not contradict it."""
        for issuer in ("agent", "lane", ">> s1/S2-P04", "s1/S2-P04", "lead"):
            with self.subTest(issuer=issuer):
                refused = self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(issued_by=issuer))
                self.assertIn("issued_by", str(refused))
        for origin in ("trusted_command", "code_host_run"):
            with self.subTest(origin=origin):
                self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(origin=origin, issued_by="agent"))
        self.assertEqual(self.counts(), (0, 0))
        # clean twin: the governor's own names are accepted
        for issuer in receipt_store.GOVERNOR_ISSUERS:
            with self.subTest(issuer=issuer):
                stored = self.store.issue(self.receipt(
                    receipt_id="R-" + issuer, acceptance_item="row " + issuer,
                    issued_by=issuer))
                self.assertEqual(stored.issued_by, issuer)
# ---------------------------------------------------------------------------
# 5.1 RUN-2/LED-3: the tree is what is on disk; git's id is what covers it.
#
# One repository, built once per process: on this workstation a git process
# costs about half a second and creating a repository several seconds, so the
# legs share one repo and one build and the assertions are the cheap part. No
# global or system git config (an empty HOME), so a checkout's line endings are
# what the test asked for. `tree_id()` compares a fresh index against HEAD and
# the legs then compare git's own ids, which is what the store stores (R23).
# ---------------------------------------------------------------------------

def make_git_env(home):
    return dict(os.environ,
                HOME=str(home), USERPROFILE=str(home),
                GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                GIT_AUTHOR_NAME="reviewer",
                GIT_AUTHOR_EMAIL="reviewer@example.invalid",
                GIT_COMMITTER_NAME="reviewer",
                GIT_COMMITTER_EMAIL="reviewer@example.invalid",
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="commit.gpgsign",
                GIT_CONFIG_VALUE_0="false")


def run_git(repo, args, env, data=None):
    result = subprocess.run(["git", "-C", str(repo)] + list(args),
                            input=data, capture_output=True, env=env)
    if result.returncode != 0:
        raise AssertionError(f"git {args} in {repo} failed: {result.stderr!r}")
    return result.stdout.decode("utf-8", "replace")


def write_and_commit(repo, env, files, message, tracked=False):
    for name, data in files.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    if tracked:
        run_git(repo, ["commit", "-q", "-am", message], env)
    else:
        run_git(repo, ["add", "-A"], env)
        run_git(repo, ["commit", "-q", "-m", message], env)


class _World:
    """One repository with one commit per leg, built once per process."""

    ready = False
    PNG = b"\x89PNG\r\n\x1a\n\x00\x00\r\n"

    @classmethod
    def build(cls):
        if cls.ready:
            return cls
        cls.root = Path(tempfile.mkdtemp(prefix="bvh-receipt-git-"))
        atexit.register(shutil.rmtree, cls.root, ignore_errors=True)
        cls.env = make_git_env(cls.root)
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        run_git(cls.repo, ["init", "-q"], cls.env)
        write_and_commit(cls.repo, cls.env,
                         {"README.md": b"one\ntwo\n",
                          "keep.txt": b"alpha\nbeta\n",
                          "a.py": b"# note\rimport os\n",
                          "logo.png": cls.PNG}, "one")
        cls.t_base = receipt_store.tree_id(cls.repo)
        cls.blob_keep = receipt_store.tracked_file_hash(cls.repo, "HEAD",
                                                        "keep.txt")

        # the same commit checked out twice: LF first, then CRLF
        cls.lf_bytes = (cls.repo / "README.md").read_bytes()
        run_git(cls.repo, ["config", "core.autocrlf", "true"], cls.env)
        (cls.repo / "README.md").unlink()
        run_git(cls.repo, ["checkout", "--", "README.md"], cls.env)
        cls.crlf_bytes = (cls.repo / "README.md").read_bytes()
        cls.t_crlf = receipt_store.tree_id(cls.repo)
        cls.blob_keep_crlf = receipt_store.tracked_file_hash(
            cls.repo, "HEAD", "keep.txt")
        run_git(cls.repo, ["config", "core.autocrlf", "false"], cls.env)
        (cls.repo / "README.md").unlink()
        run_git(cls.repo, ["checkout", "--", "README.md"], cls.env)

        # one changed byte
        write_and_commit(cls.repo, cls.env, {"keep.txt": b"alpha\nbEta\n"},
                         "byte", tracked=True)
        cls.blob_byte = receipt_store.tracked_file_hash(cls.repo, "HEAD",
                                                        "keep.txt")
        # the store's own id for that byte is taken from the batch below
        # one renamed file: the bytes are the same, the tree is not
        run_git(cls.repo, ["mv", "keep.txt", "kept.txt"], cls.env)
        run_git(cls.repo, ["commit", "-q", "-am", "rename"], cls.env)
        # one changed mode
        run_git(cls.repo, ["update-index", "--chmod=+x", "kept.txt"], cls.env)
        run_git(cls.repo, ["commit", "-q", "-m", "mode"], cls.env)
        # the binary damaged, committed (CRLF read as LF)
        write_and_commit(cls.repo, cls.env,
                         {"logo.png": cls.PNG.replace(b"\r\n", b"\n")},
                         "damaged", tracked=True)
        # a lone CR read as a line end
        write_and_commit(cls.repo, cls.env, {"a.py": b"# note\nimport os\n"},
                         "lf", tracked=True)
        # every later leg's id in one call: HEAD, then the four before it
        legs = run_git(cls.repo, ["rev-parse", "HEAD^{tree}", "HEAD~1^{tree}",
                                  "HEAD~2^{tree}", "HEAD~3^{tree}",
                                  "HEAD~4^{tree}", "HEAD~5^{tree}"],
                       cls.env).split()
        cls.t_cr, cls.t_png, cls.t_mode, cls.t_rename, cls.t_byte, git_base = legs
        cls.git_base = git_base
        # a path with a newline in it: two trees a newline-joined list confuses
        blob = run_git(cls.repo, ["hash-object", "-w", "--stdin"], cls.env,
                       data=b"1").strip()
        cls.t_sneaky = cls.mktree("a\ntracked %s  b" % blob, blob)
        cls.t_honest = cls.mktree("a", blob)
        cls.ready = True
        return cls

    @classmethod
    def mktree(cls, name, blob):
        entry = "100644 blob %s\t%s\x00" % (blob, name)
        return run_git(cls.repo, ["mktree", "-z"], cls.env,
                       data=entry.encode("utf-8")).strip()


class Hash(Base):
    """R23: the tree is git's, so a line-ending setting cannot change it."""

    @classmethod
    def setUpClass(cls):
        cls.world = _World.build()

    def test_crlf_and_lf_agree(self):
        world = self.world
        # the two checkouts really differ on disk, or this proves nothing
        self.assertEqual(world.lf_bytes, b"one\ntwo\n")
        self.assertEqual(world.crlf_bytes, b"one\r\ntwo\r\n")
        # one commit, one tree id, and the store's function is git's answer
        self.assertEqual(world.t_base, world.git_base)
        self.assertEqual(world.t_crlf, world.git_base)
        self.assertTrue(receipt_store.TREE_ID.fullmatch(world.t_base))
        # the tracked file's hash is the blob's, not the checkout's: one hash
        # for the commit, whatever the checkout did to the line endings
        self.assertEqual(world.blob_keep_crlf, world.blob_keep)

        # a receipt for that tree covers both checkouts
        one = world.t_base
        stored = self.store.issue(self.receipt(
            tree_hash=one, observed_tree_hash=one, verified_tree=one))
        self.assertEqual(self.store.validate(stored.receipt_id, one).tree_hash,
                         one)
        self.assertEqual(self.store.validate(stored.receipt_id,
                                             world.t_crlf).tree_hash, one)

    def test_a_dirty_or_unreadable_checkout_is_refused(self):
        world = self.world
        readme = world.repo / "README.md"
        original = readme.read_bytes()
        try:
            readme.write_bytes(b"one\ntwo\nchanged\n")
            refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                         receipt_store.tree_id, world.repo)
            self.assertIn("dirty", str(refused))
        finally:
            readme.write_bytes(original)
        # a directory that is not a repository at all, and a revision it lacks
        plain = world.root / "plain"
        plain.mkdir(exist_ok=True)
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_id, plain)
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.commit_tree,
                           world.repo, "no-such-revision")

    def test_a_generated_file_is_its_exact_bytes(self):
        """R23: a generated or custody file is the bytes kept, not normalised."""
        crlf = self.dir / "gen-crlf.bin"
        crlf.write_bytes(b"header\r\nbody\r\n")
        lf = self.dir / "gen-lf.bin"
        lf.write_bytes(b"header\nbody\n")
        self.assertNotEqual(receipt_store.file_hash(crlf),
                            receipt_store.file_hash(lf))
        self.assertEqual(receipt_store.file_hash(crlf),
                         receipt_store.exact_hash(b"header\r\nbody\r\n"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.file_hash,
                           self.dir / "absent.bin")

    def test_a_reparse_point_is_not_hashed_through(self):
        """A junction is not a symlink (`islink` says False), so it needs a test."""
        target = self.dir / "target"
        target.mkdir()
        (target / "x.txt").write_bytes(b"x\n")
        link = self.dir / "link"
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, OSError) as exc:      # pragma: no cover
            self.fail(f"a junction could not be made here: {exc}")
        self.assertFalse(os.path.islink(link))
        self.assertTrue(sweeper.is_reparse_point(link))
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.file_hash, link)
        self.assertIn("reparse", str(refused))
        self.assertEqual(receipt_store.file_hash(target / "x.txt"),
                         receipt_store.exact_hash(b"x\n"))


class TreeHistory(Base):
    """One commit per leg: bytes, name, mode, binary, line end, odd name."""

    @classmethod
    def setUpClass(cls):
        cls.world = _World.build()

    def test_one_changed_byte_changes_the_hash(self):
        world = self.world
        # the store's own id moves for one byte, and the blob does too
        self.assertNotEqual(world.t_base, world.t_byte)
        self.assertNotEqual(world.blob_keep, world.blob_byte)
        # a rename keeps the bytes and changes the tree
        self.assertNotEqual(world.t_byte, world.t_rename)
        # so does a mode
        self.assertNotEqual(world.t_rename, world.t_mode)
        # and the store refuses a receipt for a tree that has moved on
        stored = self.store.issue(self.receipt(
            tree_hash=world.t_base, observed_tree_hash=world.t_base,
            verified_tree=world.t_base))
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH, self.store.validate,
                           stored.receipt_id, world.t_byte)

    def test_a_damaged_binary_is_not_the_same_tree(self):
        world = self.world
        self.assertNotEqual(world.t_mode, world.t_png)
        stored = self.store.issue(self.receipt(
            tree_hash=world.t_mode, observed_tree_hash=world.t_mode,
            verified_tree=world.t_mode))
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH, self.store.validate,
                           stored.receipt_id, world.t_png)

    def test_a_lone_carriage_return_is_a_byte_not_a_line_end(self):
        self.assertNotEqual(self.world.t_png, self.world.t_cr)

    def test_a_newline_in_a_path_is_not_ambiguous(self):
        """A path is git's field, not a line in a digest list of ours."""
        self.assertNotEqual(self.world.t_sneaky, self.world.t_honest)


# ---------------------------------------------------------------------------
# Round 3: the tree is what is on disk, not what git says about it.
#
# `tree_id()` compares a fresh index against HEAD, so the ways a checkout can
# lie to `git status` are refused: an `assume-unchanged` or `skip-worktree`
# flag hiding an edit, an inherited `GIT_*` variable pointing git at another
# repository, a `.git` directory or a subdirectory handed in as the checkout,
# and a tree that holds a submodule.
# ---------------------------------------------------------------------------

class TreeIdentity(Base):
    """The ways a checkout can lie to `git status`, on the one built world.

    Each test restores what it changes, so the world is clean for the next one
    (this class sorts after every other git class in this file).
    """

    @classmethod
    def setUpClass(cls):
        cls.world = _World.build()

    def setUp(self):
        super().setUp()
        self.repo = self.world.repo
        self.env = self.world.env
        self.head_tree = run_git(self.repo, ["rev-parse", "HEAD^{tree}"],
                                 self.env).strip()

    def sparse_checkout(self):
        """A small checkout with one file at the top and one in a subdirectory."""
        checkout = Path(tempfile.mkdtemp(prefix="bvh-sparse-"))
        self.addCleanup(shutil.rmtree, checkout, ignore_errors=True)
        run_git(checkout, ["init", "-q"], self.env)
        write_and_commit(checkout, self.env,
                         {"a.txt": b"a\n", "sub/b.txt": b"b\n"}, "one")
        return checkout

    def with_env(self, **values):
        saved = {key: os.environ.get(key) for key in values}
        os.environ.update(values)

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)
        return restore

    def edit(self, name="a.py", data=b"EVIL\n"):
        """Change one tracked file, and put it back when the test ends."""
        path = self.repo / name
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        path.write_bytes(data)
        return path

    def test_an_edit_hidden_by_a_flag_is_still_refused(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                run_git(self.repo, ["update-index", flag, "kept.txt"],
                        self.env)
                self.addCleanup(run_git, self.repo,
                                ["update-index", flag.replace("--", "--no-"),
                                 "kept.txt"], self.env)
                self.edit("kept.txt", b"EVIL\n")
                refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                             receipt_store.tree_id, self.repo)
                self.assertIn("dirty", str(refused))

    def test_an_inherited_git_variable_cannot_point_at_another_repository(self):
        self.edit("a.py")
        for name, value in (
                ("GIT_DIR", str((self.repo / ".git"))),
                ("GIT_WORK_TREE", str(self.dir))):
            with self.subTest(variable=name):
                restore = self.with_env(**{name: value})
                refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                             receipt_store.tree_id, self.repo)
                self.assertIn("dirty", str(refused))
                restore()

    def test_a_git_directory_or_a_subdirectory_is_not_a_checkout(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_id,
                           self.repo / ".git")
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "b.txt").write_bytes(b"b")
        self.addCleanup(shutil.rmtree, sub, ignore_errors=True)
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.tree_id, sub)
        self.assertIn("top level", str(refused))

    def test_the_repositorys_own_index_and_objects_are_not_touched(self):
        index = (self.repo / ".git") / "index"
        before_index = index.read_bytes()
        objects = (self.repo / ".git") / "objects"

        def inventory():
            return sorted((str(entry.relative_to(objects)),
                           entry.stat().st_size)
                          for entry in objects.rglob("*") if entry.is_file())

        before_objects = inventory()
        self.assertEqual(receipt_store.tree_id(self.repo), self.head_tree)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual(inventory(), before_objects)

    def test_an_untracked_file_is_seen(self):
        stray = self.repo / "stray.txt"
        stray.write_bytes(b"x")
        self.addCleanup(stray.unlink)
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.tree_id, self.repo)
        self.assertIn("dirty", str(refused))

    def test_the_tree_of_another_commit_is_not_a_claim_about_the_checkout(self):
        """`commit_tree` reads the repository; `tree_id` reads the disk."""
        earlier = run_git(self.repo, ["rev-parse", "HEAD~1^{tree}"],
                          self.env).strip()
        self.assertNotEqual(earlier, self.head_tree)
        self.assertEqual(receipt_store.commit_tree(self.repo, "HEAD~1"),
                         earlier)
        self.edit("a.py")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_id,
                           self.repo)
        self.assertEqual(receipt_store.commit_tree(self.repo, "HEAD"),
                         self.head_tree)

    def test_a_sparse_checkout_with_a_missing_file_is_refused(self):
        """A sparse checkout's index carries skip-worktree, which `read-tree`
        would copy into the fresh index and `add -A` would then honour."""
        checkout = self.sparse_checkout()
        run_git(checkout, ["sparse-checkout", "set", "--no-cone", "/a.txt"],
                self.env)
        self.assertFalse((checkout / "sub" / "b.txt").exists())
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.tree_id, checkout)
        self.assertIn("dirty", str(refused))

    def test_a_sparse_checkout_with_an_altered_file_is_refused(self):
        checkout = self.sparse_checkout()
        run_git(checkout, ["sparse-checkout", "set", "--no-cone", "/a.txt"],
                self.env)
        (checkout / "sub").mkdir(exist_ok=True)
        (checkout / "sub" / "b.txt").write_bytes(b"EVIL\n")
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.tree_id, checkout)
        self.assertIn("dirty", str(refused))

    def test_a_sparse_configuration_alone_cannot_hide_an_edit(self):
        """Only the config and the sparse file set: the disk still decides."""
        checkout = self.sparse_checkout()
        run_git(checkout, ["config", "core.sparseCheckout", "true"], self.env)
        (checkout / ".git" / "info").mkdir(exist_ok=True)
        (checkout / ".git" / "info" / "sparse-checkout").write_text(
            "/a.txt\n", encoding="utf-8")
        (checkout / "sub" / "b.txt").write_bytes(b"EVIL\n")
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.tree_id, checkout)
        self.assertIn("dirty", str(refused))

    def test_a_tree_with_a_submodule_is_refused_by_name(self):
        """A gitlink in HEAD's tree: the entry is another repository."""
        conn_top = run_git(self.repo, ["rev-parse", "HEAD"], self.env).strip()
        commit = run_git(self.repo, ["rev-parse", "HEAD~1"], self.env).strip()
        run_git(self.repo, ["update-index", "--add", "--cacheinfo",
                            "160000,%s,sm" % commit], self.env)
        run_git(self.repo, ["commit", "-q", "-m", "gitlink"], self.env)
        try:
            refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                         receipt_store.tree_id, self.repo)
            self.assertIn("submodule", str(refused))
        finally:
            run_git(self.repo, ["update-index", "--force-remove", "sm"],
                    self.env)
            run_git(self.repo, ["reset", "-q", "--hard", conn_top], self.env)


# ---------------------------------------------------------------------------
# One record: the row and its event, checked as one thing.
# ---------------------------------------------------------------------------

class Coupling(Base):
    def test_a_failed_receipt_flipped_to_passed_is_refused(self):
        """The guard lets a failed row be rewritten; the readers do not."""
        self.store.issue(self.receipt(receipt_id="R-F",
                                      terminal_status="failed"))
        conn = self.ledger.connection()
        conn.execute("UPDATE receipts SET terminal_status='passed' "
                     "WHERE id='R-F'")
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     self.store.validate, "R-F", "tree")
        self.assertIn("does not describe itself", str(refused))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read, "R-F")

        # the same with the other fields a rewrite could carry
        self.store.issue(self.receipt(receipt_id="R-R", acceptance_item="row 2",
                                      terminal_status="failed"))
        conn.execute("UPDATE receipts SET terminal_status='passed', "
                     "acceptance_item='other-item', artifact_hash='zz', "
                     "origin='code_host_run' WHERE id='R-R'")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.validate,
                           "R-R", "tree")
        # and a REPLACE of one is refused by the table's own guard
        values = self.write_row_directly("R-S", "tree", terminal_status="failed")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT OR REPLACE INTO receipts(%s) VALUES(%s)"
                % (", ".join(ROW_COLUMNS), ", ".join("?" * len(ROW_COLUMNS))),
                tuple(dict(values, terminal_status="passed")[name]
                      for name in ROW_COLUMNS))

    def test_a_row_altered_in_item_artifact_or_origin_is_refused(self):
        self.store.issue(self.receipt(receipt_id="R-A",
                                      terminal_status="failed"))
        conn = self.ledger.connection()
        for statement, value in (
                ("UPDATE receipts SET acceptance_item=? WHERE id='R-A'",
                 ("other-item",)),
                ("UPDATE receipts SET artifact_hash=? WHERE id='R-A'", ("zz",)),
                ("UPDATE receipts SET origin=? WHERE id='R-A'",
                 ("code_host_run",)),
                ("UPDATE receipts SET tree_hash=?, observed_tree_hash=? "
                 "WHERE id='R-A'", ("other-tree", "other-tree"))):
            with self.subTest(statement=statement):
                conn.execute(statement, value)
                refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                             self.store.read, "R-A")
                self.assertIn("does not describe itself", str(refused))

    def test_an_event_of_another_kind_is_not_a_receipt_event(self):
        values = self.write_row_directly("R-K", "tree-k",
                                         terminal_status="passed")
        self.write_event_directly("R-K", kind="write", evidence_hash="tree-k",
                                  payload=self.payload_for(values))
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     self.store.read, "R-K")
        self.assertIn("no ledger event of kind 'receipt'", str(refused))

    def test_a_second_receipt_event_is_refused(self):
        """One receipt is one event of its kind."""
        conn = self.ledger.connection()
        self.store.issue(self.receipt(receipt_id="R-E", acceptance_item="row 5"))
        values = dict(conn.execute("SELECT * FROM receipts WHERE id='R-E'")
                      .fetchone())
        self.write_event_directly("R-E", kind="receipt",
                                  evidence_hash=values["tree_hash"],
                                  payload=self.payload_for(values))
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read,
                                     "R-E")
        self.assertIn("receipt events", str(refused))

    def test_a_later_event_of_another_kind_does_not_break_the_receipt(self):
        """Only events of the receipt's own kind are its record (round 3)."""
        self.store.issue(self.receipt(receipt_id="R-D"))
        for kind in ("refusal", "anchor", "write", "note"):
            with self.subTest(kind=kind):
                self.write_event_directly("R-D", kind=kind,
                                          payload={"why": "x"})
                self.assertEqual(self.store.read("R-D").receipt_id, "R-D")
                self.assertEqual(self.store.validate("R-D", "tree").receipt_id,
                                 "R-D")

    def test_an_event_that_disagrees_on_one_field_is_refused(self):
        for index, (name, column) in enumerate(receipt_store.PAYLOAD_FIELDS):
            with self.subTest(field=name):
                receipt_id = "R-F%d" % index
                values = self.write_row_directly(
                    receipt_id, "tree-f", terminal_status="passed",
                    acceptance_item="row %d" % index)
                payload = dict(self.payload_for(values))
                payload[name] = "other" if payload[name] != "other" else "x"
                self.write_event_directly(receipt_id, evidence_hash="tree-f",
                                          payload=payload)
                refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                             self.store.read, receipt_id)
                self.assertIn("disagrees with its row on %s" % name,
                              str(refused))

        # the event's evidence hash must be the row's too
        values = self.write_row_directly("R-FHASH", "tree-h",
                                         terminal_status="passed")
        payload = dict(self.payload_for(values), evidence_hash="other")
        self.write_event_directly("R-FHASH", evidence_hash="tree-h",
                                  payload=payload)
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read,
                                     "R-FHASH")
        self.assertIn("another evidence hash", str(refused))

    def test_a_clean_twin_of_the_coupling_passes(self):
        """A row written directly, with a truthful row and event, reads fine."""
        values = self.write_row_directly("R-CLEAN", "tree-c",
                                         terminal_status="failed")
        self.write_event_directly("R-CLEAN", evidence_hash="tree-c",
                                  payload=self.payload_for(values))
        read = self.store.read("R-CLEAN")
        self.assertEqual(read.terminal_status, "failed")
        self.assertEqual(self.store.validate("R-CLEAN", "tree-c").receipt_id,
                         "R-CLEAN")

    def test_an_altered_row_is_named_and_the_honest_receipt_is_refused(self):
        """The altered row is final, so the store says what to do instead."""
        self.store.issue(self.receipt(receipt_id="R-BAD",
                                      terminal_status="failed"))
        self.ledger.connection().execute(
            "UPDATE receipts SET terminal_status='passed' WHERE id='R-BAD'")
        refused = self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(receipt_id="R-HONEST"))
        self.assertIn("R-BAD", str(refused))
        self.assertIn("does not describe itself", str(refused))
        self.assertIn("restore", str(refused))
        self.assertEqual(self.counts(), (1, 1))
        # and the altered row cannot be repaired through the store's verbs
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read, "R-BAD")

    def test_an_altered_usage_id_is_refused(self):
        """The hash covers the usage columns too, not only the evidence list."""
        self.store.issue(self.receipt(receipt_id="R-U", usage_state="reported",
                                      usage_id="U-1",
                                      terminal_status="failed"))
        self.ledger.connection().execute(
            "UPDATE receipts SET usage_id='U-2' WHERE id='R-U'")
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read,
                                     "R-U")
        self.assertIn("does not describe itself", str(refused))

    def test_the_store_computes_the_evidence_hash_and_it_covers_the_row(self):
        """A caller's evidence hash is a claim; the store hashes what it writes."""
        first = self.store.issue(self.receipt(receipt_id="R-H1",
                                             acceptance_item="row 1"))
        self.assertNotEqual(first.evidence_hash, "ev")
        self.assertEqual(first.evidence_hash,
                         receipt_store.evidence_hash(
                             self.receipt(receipt_id="R-H1",
                                          acceptance_item="row 1")))
        # an absent usage is hashed as the unknown it is stored as
        self.assertEqual(
            receipt_store.evidence_hash(self.receipt(usage_state=None)),
            receipt_store.evidence_hash(self.receipt(usage_state="unknown")))
        # one changed field is a different receipt
        self.assertNotEqual(
            first.evidence_hash,
            receipt_store.evidence_hash(self.receipt(
                receipt_id="R-H1", acceptance_item="row 1",
                artifact_hash="other")))

    def test_a_passed_receipt_cannot_be_updated_replaced_or_deleted(self):
        """The guards on the table this package owns, on every verb S2-IF lists."""
        self.store.issue(self.receipt())
        conn = self.ledger.connection()
        marks = ", ".join("?" * len(ROW_COLUMNS))
        columns = ", ".join(ROW_COLUMNS)
        row = ("R-1", TICKET, None, "row 16", "A-1", "session", "sid-1",
               "governor", "in", "art", "tree", "tree", "passed", "tree",
               None, "unknown", "governor", NOW, "ev")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE receipts SET artifact_hash='other' WHERE id='R-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM receipts WHERE id='R-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR REPLACE INTO receipts(%s) VALUES(%s)"
                         % (columns, marks), row)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR IGNORE INTO receipts(%s) VALUES(%s)"
                         % (columns, marks), row)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO receipts(%s) VALUES(%s) ON CONFLICT(id) "
                         "DO UPDATE SET artifact_hash='other'"
                         % (columns, marks), row)
        self.assertEqual(self.counts(), (1, 1))


# ---------------------------------------------------------------------------
# The transaction and the error paths: what a mutant must not remove.
# ---------------------------------------------------------------------------

class Recording:
    """The real connection, with its statements recorded and one failing."""

    def __init__(self, conn, fail=None):
        self._conn = conn
        self.statements = []
        self.fail = fail or {}

    def execute(self, sql, *params):
        self.statements.append(sql)
        for marker, error in self.fail.items():
            if sql.split("\n")[0].strip().startswith(marker):
                raise error
        return self._conn.execute(sql, *params)

    @property
    def in_transaction(self):
        return self._conn.in_transaction


class TeeLedger:
    """The real ledger, opening the store on the recording connection."""

    def __init__(self, ledger, conn):
        self._ledger = ledger
        self._conn = conn

    def connection(self):
        return self._conn

    def append(self, conn, event, expected_revision):
        return self._ledger.append(conn, event, expected_revision)


class Runtime(Base):
    def test_the_transaction_begins_immediately(self):
        """`BEGIN IMMEDIATE`, not a deferred BEGIN that fails at COMMIT."""
        proxy = Recording(self.ledger.connection())
        store = receipt_store.ReceiptStore(TeeLedger(self.ledger, proxy))
        store.issue(self.receipt())
        first = [statement.split("\n")[0].strip()
                 for statement in proxy.statements]
        self.assertIn("BEGIN IMMEDIATE", first)
        self.assertEqual(first[0], "BEGIN IMMEDIATE")
        self.assertIn("COMMIT", first)

    def test_a_failed_commit_is_refused(self):
        """A COMMIT that fails is a refusal, and the row is not there."""
        proxy = Recording(self.ledger.connection(),
                          fail={"COMMIT": sqlite3.OperationalError(
                              "database is locked")})
        store = receipt_store.ReceiptStore(TeeLedger(self.ledger, proxy))
        self.assertRefused(ifc.LOCK_HELD, store.issue, self.receipt())
        self.assertEqual(self.counts(), (0, 0))

    def test_a_refusal_inside_a_callers_transaction_rolls_back_only_its_work(self):
        conn = self.ledger.connection()
        conn.execute("BEGIN IMMEDIATE")

        def broken(holder, receipt, digest):
            raise sqlite3.IntegrityError("CHECK constraint failed: injected")

        with mock.patch.object(receipt_store, "_insert_row", broken):
            self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                               self.receipt())
        # inside the same transaction the event is gone already
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='receipt'").fetchone()[0],
            0)
        # and the caller's transaction is still usable
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
        conn.execute("ROLLBACK")
        self.assertEqual(self.counts(), (0, 0))

    def test_a_failed_release_is_refused(self):
        """Inside a caller's transaction the unit ends with RELEASE, and a
        RELEASE that fails is a refusal like a failed COMMIT."""
        conn = self.ledger.connection()
        conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(conn.execute, "ROLLBACK")
        proxy = Recording(conn, fail={"RELEASE": sqlite3.OperationalError(
            "database is locked")})
        store = receipt_store.ReceiptStore(TeeLedger(self.ledger, proxy))
        self.assertRefused(ifc.LOCK_HELD, store.issue, self.receipt())
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM receipts").fetchone()[0], 0)

    def test_a_success_inside_a_callers_transaction_is_provisional(self):
        conn = self.ledger.connection()
        conn.execute("BEGIN IMMEDIATE")
        self.store.issue(self.receipt())
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
        conn.execute("ROLLBACK")
        self.assertEqual(self.counts(), (0, 0))

    def test_a_busy_store_is_lock_held(self):
        other = state_schema.open_control(self.path, create=False)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.ledger.connection().execute("PRAGMA busy_timeout=200")
        refused = self.assertRefused(ifc.LOCK_HELD, self.store.issue,
                                     self.receipt())
        self.assertIn("another writer", str(refused))
        other.execute("ROLLBACK")
        # the same write goes through once the holder is gone
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_closed_connection_is_a_documented_refusal(self):
        self.ledger.connection().close()
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt())


# ---------------------------------------------------------------------------
# Atomicity: the receipt and its ledger event commit together or not at all.
# ---------------------------------------------------------------------------

class LedgerCoupling(Base):
    def test_a_receipt_and_its_event_commit_together(self):
        stored = self.store.issue(self.receipt(tree_hash="tree-t",
                                              observed_tree_hash="tree-t",
                                              verified_tree="tree-t"))
        conn = self.ledger.connection()
        events = conn.execute(
            "SELECT id, entity_type, entity_id, kind, evidence_hash, payload "
            "FROM events WHERE kind='receipt'").fetchall()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["entity_type"], "receipt")
        self.assertEqual(event["entity_id"], stored.receipt_id)
        self.assertEqual(event["evidence_hash"], "tree-t")
        self.assertEqual(json.loads(event["payload"])["tree_hash"], "tree-t")
        self.assertEqual(stored.evidence_hash,
                         json.loads(event["payload"])["evidence_hash"])

    def test_a_failed_row_write_rolls_the_event_back(self):
        def broken(conn, receipt, evidence_hash):
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(receipt_store, "_insert_row", broken):
            self.assertRefused(ifc.SCHEMA_REFUSED, self.store.issue,
                               self.receipt())
        self.assertEqual(self.counts(), (0, 0))
        # and the store still writes afterwards: nothing was left open
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_killed_process_leaves_neither(self):
        """The process dies after the ledger event and before the receipt row."""
        spec = json.dumps({
            "receipt_id": "R-KILLED", "ticket_key": TICKET,
            "acceptance_item": "row 23", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "tree-k", "observed_tree_hash": "tree-k",
            "terminal_status": "passed", "verified_tree": "tree-k",
            "issued_by": "governor", "issued_at": NOW,
            "usage_state": "unknown", "evidence_hash": "ev",
        })
        script = "\n".join([
            "import json, os, sys",
            "sys.path.insert(0, sys.argv[1])",
            "import interfaces as ifc, ledger, receipt_store",
            "def die(conn, receipt, evidence_hash):",
            "    os._exit(9)",
            "receipt_store._insert_row = die",
            "store = receipt_store.ReceiptStore(ledger.Ledger.open(sys.argv[2]))",
            "store.issue(ifc.Receipt(**json.loads(sys.argv[3])))",
        ])
        child = subprocess.run(
            [sys.executable, "-c", script, str(ROOT / "core"), str(self.path),
             spec], capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 9,
                         f"child said: {child.stdout} {child.stderr}")
        # nothing of the transaction is visible after the crash
        self.assertEqual(self.counts(), (0, 0))
        conn = self.ledger.connection()
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0],
                         "ok")
        # and the same receipt is written once afterwards, by the same store
        self.assertIsInstance(self.store.issue(self.receipt(
            receipt_id="R-KILLED", tree_hash="tree-k",
            observed_tree_hash="tree-k", verified_tree="tree-k")), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_the_same_receipt_id_is_refused_twice(self):
        self.store.issue(self.receipt())
        refused = self.assertRefused(ifc.RECEIPT_EXISTS, self.store.issue,
                                     self.receipt())
        self.assertIn("receipt_id", str(refused))
        self.assertEqual(self.counts(), (1, 1))

    def test_a_receipt_event_without_its_row_is_refused(self):
        """The other `receipt_exists` path: the event is there, the row is not."""
        conn = self.store.connection()
        conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                     "entity_id, state_to, revision_before, revision_after) "
                     "VALUES('receipt:R-EV', "
                     "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), 't', "
                     "'receipt', 'receipt', 'R-EV', 'passed', 0, 1)")
        refused = self.assertRefused(ifc.RECEIPT_EXISTS, self.store.issue,
                                     self.receipt(receipt_id="R-EV"))
        self.assertIn("ledger event", str(refused))
        self.assertEqual(self.counts(), (0, 1))

    def test_the_store_refusal_maps_a_duplicate_to_receipt_exists(self):
        """`_store_refusal`'s unique path: a duplicate that got past the read."""
        refusal = receipt_store._store_refusal(
            "issue", sqlite3.IntegrityError("UNIQUE constraint failed: "
                                            "receipts.id"))
        self.assertEqual(refusal.code, ifc.RECEIPT_EXISTS)

    def test_one_passed_receipt_per_tree_and_a_failed_one_blocks_nothing(self):
        self.store.issue(self.receipt(receipt_id="R-A"))
        self.assertRefused(ifc.RECEIPT_EXISTS, self.store.issue,
                           self.receipt(receipt_id="R-B"))
        # a failed receipt for the same item and tree blocks nothing
        failed = self.store.issue(self.receipt(
            receipt_id="R-F", terminal_status="failed", verified_tree="tree"))
        self.assertEqual(failed.terminal_status, "failed")
        # a passed receipt for another tree is a new receipt
        other = self.store.issue(self.receipt(
            receipt_id="R-C", tree_hash="tree-2",
            observed_tree_hash="tree-2", verified_tree="tree-2"))
        self.assertEqual(other.tree_hash, "tree-2")
        self.assertEqual(self.counts(), (3, 3))

    def test_validate_returns_a_failed_receipt_and_says_so(self):
        """A consumer reads terminal_status; the record is checked, not the pass."""
        stored = self.store.issue(self.receipt(receipt_id="R-FAIL",
                                              terminal_status="failed"))
        checked = self.store.validate(stored.receipt_id, "tree")
        self.assertEqual(checked.terminal_status, "failed")
        self.assertEqual(self.store.read("R-FAIL").terminal_status, "failed")

    def test_the_store_opens_the_ledgers_connection(self):
        """One store, one open path: the ledger's (S2.md rule 5)."""
        self.assertIs(self.store.connection(), self.ledger.connection())
        self.assertIs(self.store._conn, self.ledger.connection())


# ---------------------------------------------------------------------------
# The frozen contract suite, in implemented mode, against the real store.
# ---------------------------------------------------------------------------

class Contract(Base):
    def factory(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-receipt-f-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        store_ledger = ledger_mod.Ledger.create(directory / "control.db", at=NOW)
        self.addCleanup(store_ledger.close)
        store = receipt_store.ReceiptStore(store_ledger)
        contract_suite.seed(store.connection())
        return store

    def test_the_real_receipt_store_passes_the_frozen_suite(self):
        contract_suite.check_interface(self, "ReceiptStore", impl=self.factory(),
                                       expect="implemented", factory=self.factory)

    def test_the_sqlite_double_still_passes_it(self):
        import sqlite_doubles  # test code, the smaller reference
        contract_suite.check_interface(
            self, "ReceiptStore", impl=sqlite_doubles.SqliteReceiptStore(),
            expect="implemented", factory=sqlite_doubles.SqliteReceiptStore)

    def test_the_other_interfaces_are_still_stubs(self):
        """Stubs stay for what this package does not own."""
        for name in ("StateService", "LeaseStore", "AuthorityRegister",
                     "Ledger", "TrackerAdapter", "CodeHost"):
            with self.subTest(interface=name):
                contract_suite.check_interface(self, name, impl=ifc.stub(name),
                                               expect="stub")


if __name__ == "__main__":
    unittest.main()
