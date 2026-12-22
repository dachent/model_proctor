#!/usr/bin/env python3
"""receipt_store — LED-3 on `control.db`: a receipt and its ledger event.

What a receipt is
=================
A receipt records what the governor itself observed for one acceptance item on
one tree: the #121 evidence fields (assignment, provider, input and artifact
hashes, terminal status, verified tree, usage). It is the governor's record, so
two rules are enforced where a store can enforce one:

  * the origin is a closed list and `spool` is refused: a spool request may ask
    for a receipt and never supply one (LED-3 R11);
  * the receipt **and** its ledger event are written in one transaction on the
    ledger's own connection, event first. A crash between them leaves neither,
    and `validate` refuses a receipt whose ledger event is missing or names
    another tree.

That last point is what "the tree the ledger records" means here: the tree lives
in the ledger, and a receipt that does not agree with it is not a receipt. The
table's own guards make a passed receipt final (no UPDATE, DELETE or REPLACE),
so a passed receipt can never be moved to another tree: a new tree gets a new
receipt.

The hash rule (LED-3 R23)
=========================
A tracked file is hashed as its committed blob — CRLF and a lone CR become LF, so
a CRLF checkout and an LF one give one hash and a line-ending setting cannot
change what a receipt covers (`ledger.text_hash`, P02's, unchanged). A generated
or custody file is hashed as the exact bytes kept. A tree is the hash of its
sorted `(path, digest, kind)` rows, and a reparse point is refused rather than
read through: a junction is not a symlink (`sweeper.is_reparse_point`, S1b's).

Who opens the connection
========================
The caller's ledger does (`Ledger.connection()`), and nothing here opens a store
of its own. The transaction is made here because `interfaces.py` fixes
`Ledger.append` as "made inside the caller's transaction, so P03, P04, P07 and
P12 never depend on P02's private API" — the ledger has no public unit yet (the
lane report records that wish).

Refusals
========
Every `sqlite3` error becomes a documented refusal: `lock_held` for a busy or
locked store, `schema_refused` for a store that cannot be written,
`receipt_incomplete` for a constraint the arguments break. Success is reported
only after `COMMIT` returned.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import re
import sqlite3

import interfaces as ifc
import ledger as ledger_mod
import state_schema as schema
import sweeper

TRACKED = "tracked"
EXACT = "exact"
HASH_KINDS = (TRACKED, EXACT)
INTERFACE = "ReceiptStore"

# The identifier shape S2.md settles for a spool name, used here for the one
# tracker key a receipt may name: a receipt for 17 tickets (lesson #23) is not a
# receipt for one acceptance item.
TICKET_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

# The columns the store writes, in one place: the rebuild recipe in S2.md needs
# the writable column list of a table, and the tests write a row behind the
# store's back to prove `validate` does not trust it.
ROW_COLUMNS = ("id", "ticket_key", "run_id", "acceptance_item", "assignment_id",
               "provider_kind", "provider_id", "origin", "input_hash",
               "artifact_hash", "tree_hash", "observed_tree_hash",
               "terminal_status", "verified_tree", "usage_id", "usage_state",
               "issued_by", "issued_at", "evidence_hash")



def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _has_surrogate(text):
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


# ---------------------------------------------------------------------------
# The hash rule (LED-3 R23).
# ---------------------------------------------------------------------------

def _bytes(call, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    else:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"not text or bytes: {type(data).__name__}")
    return data


def tracked_hash(data):
    """A tracked text's canonical hash: CRLF and CR are LF, so a checkout agrees."""
    return ledger_mod.text_hash(_bytes("tracked_hash", data))


def exact_hash(data):
    """A generated or custody file's hash: the exact bytes kept, never normalised."""
    return hashlib.sha256(_bytes("exact_hash", data)).hexdigest()


def file_hash(path, kind=TRACKED):
    """One file's digest under the rule its class asks for.

    A path that is itself a reparse point is refused, not read through: measuring
    the link measures the target (`sweeper.is_reparse_point`, S1b's — a junction
    is not a symlink to `os.path.islink`). A *walk* below a link is the walker's
    job, and `core/sweeper.py` is the walker that refuses one.
    """
    if kind not in HASH_KINDS:
        _refuse("file_hash", ifc.RECEIPT_INCOMPLETE,
                f"{kind!r} is not a hash kind; one of {HASH_KINDS}")
    if sweeper.is_reparse_point(path):
        _refuse("file_hash", ifc.RECEIPT_INCOMPLETE,
                f"reparse point, never read through: {path}")
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        _refuse("file_hash", ifc.RECEIPT_INCOMPLETE,
                f"unreadable, so it cannot be hashed: {type(exc).__name__}: {exc}")
    return tracked_hash(data) if kind == TRACKED else exact_hash(data)


def tree_hash(entries):
    """The digest of a tree: its sorted `(kind, digest, path)` rows.

    `entries` is a mapping `path -> digest` (every row a tracked blob) or an
    iterable of `(path, digest)` / `(path, digest, kind)` triples. An empty tree
    is refused: it is not the tree a receipt covers.
    """
    rows = entries.items() if hasattr(entries, "items") else entries
    rendered = []
    seen = set()
    for entry in rows:
        if isinstance(entry, str):
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"a tree row is a path and its digest, not {entry!r}")
        try:
            length = len(entry)
        except TypeError:
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"not a tree row: {entry!r}")
        if length == 2:
            path, digest = entry
            kind = TRACKED
        elif length == 3:
            path, digest, kind = entry
        else:
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"not a tree row: {entry!r}")
        if not isinstance(path, str) or not path.strip():
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"a tree row needs a path: {path!r}")
        if path in seen:
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"two rows for one path: {path!r}")
        seen.add(path)
        if not isinstance(digest, str) or not digest.strip():
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"a tree row needs a digest: {path!r}")
        if kind not in HASH_KINDS:
            _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                    f"{kind!r} is not a hash kind: {path!r}")
        rendered.append("%s %s  %s" % (kind, digest, path))
    if not rendered:
        _refuse("tree_hash", ifc.RECEIPT_INCOMPLETE,
                "an empty tree is not a tree")
    body = "\n".join(sorted(rendered))
    return "tree:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def evidence_hash(receipt):
    """The hash of the row a receipt becomes, computed by the store.

    A caller's own `evidence_hash` is a claim, not evidence: the store hashes
    the fields it is about to write, in the normalised form it writes them (an
    absent usage is `unknown`, as 4.3a item 5 says), so a row changed afterwards
    no longer matches its own hash.
    """
    values = {
        "id": receipt.receipt_id, "ticket_key": receipt.ticket_key,
        "run_id": receipt.run_id, "acceptance_item": receipt.acceptance_item,
        "assignment_id": receipt.assignment_id,
        "provider_kind": receipt.provider_kind,
        "provider_id": receipt.provider_id, "origin": receipt.origin,
        "input_hash": receipt.input_hash,
        "artifact_hash": receipt.artifact_hash,
        "tree_hash": receipt.tree_hash,
        "observed_tree_hash": receipt.observed_tree_hash,
        "terminal_status": receipt.terminal_status,
        "verified_tree": receipt.verified_tree, "usage_id": receipt.usage_id,
        "usage_state": getattr(receipt, "usage_state", None) or "unknown",
        "issued_by": receipt.issued_by, "issued_at": receipt.issued_at,
    }
    body = json.dumps(values, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# One unit of work, on the caller's (the ledger's) connection.
# ---------------------------------------------------------------------------

def _store_refusal(call, error):
    """A raw sqlite error, said in words the caller can act on."""
    if isinstance(error, sqlite3.ProgrammingError):
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.RECEIPT_INCOMPLETE,
            f"the connection is closed or cannot be used: nothing was written: "
            f"{error}")
    if isinstance(error, sqlite3.IntegrityError):
        broken = str(error).lower()
        for marker in ("unique", "primary key", "receipt_already_passed"):
            if marker in broken:
                return ifc.InterfaceRefused(
                    INTERFACE, call, ifc.RECEIPT_INCOMPLETE,
                    f"that receipt already exists: {error}")
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.RECEIPT_INCOMPLETE,
            f"a constraint the arguments break: {error}")
    lowered = str(error).lower()
    if "readonly" in lowered or "read-only" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            "the store is not writable (a read-only handle or volume); "
            "retrying does not help")
    if "locked" in lowered or "busy" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.LOCK_HELD,
            "another writer holds the store, or this transaction's snapshot is "
            "stale: end the transaction and begin it again")
    if "disk i/o" in lowered or "disk full" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            "the store's write failed on disk; the transaction was rolled back "
            "and nothing of it is visible")
    return ifc.InterfaceRefused(
        INTERFACE, call, ifc.SCHEMA_REFUSED,
        f"the store refused the write: {error}")


_UNIT_COUNTER = [0]


class _unit:
    """The caller's transaction, or its own; a refusal rolls back to here.

    The same rule as the ledger's own unit, and not that object: `interfaces`
    fixes the append as inside the caller's transaction. Success is reported
    only after COMMIT (or the savepoint's RELEASE) returned.
    """

    def __init__(self, conn, call):
        self.call = call
        try:
            self.conn = conn
            self.own = not conn.in_transaction
        except sqlite3.Error as exc:
            raise _store_refusal(call, exc) from None
        except AttributeError:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    "the ledger did not give a store connection")
        self.name = None

    def __enter__(self):
        try:
            if self.own:
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                _UNIT_COUNTER[0] += 1
                self.name = "bvh_receipt_unit_%d" % _UNIT_COUNTER[0]
                self.conn.execute("SAVEPOINT %s" % self.name)
        except sqlite3.Error as exc:
            raise _store_refusal(self.call, exc) from None
        return self

    def __exit__(self, kind, exc, trace):
        if self.own:
            if exc is None:
                try:
                    self.conn.execute("COMMIT")
                except sqlite3.Error as error:
                    self._rollback()
                    raise _store_refusal(self.call, error) from None
            else:
                self._rollback()
        elif self.name is not None:
            if exc is None:
                try:
                    self.conn.execute("RELEASE %s" % self.name)
                except sqlite3.Error as error:
                    self._rollback_nested()
                    raise _store_refusal(self.call, error) from None
            else:
                self._rollback_nested()
        if isinstance(exc, sqlite3.Error):
            raise _store_refusal(self.call, exc) from None
        return False

    def _rollback(self):
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _rollback_nested(self):
        try:
            self.conn.execute("ROLLBACK TO %s" % self.name)
            self.conn.execute("RELEASE %s" % self.name)
        except sqlite3.Error:
            pass


def _insert_row(conn, receipt, digest):
    """The one write of the row. A test kills the process here, on purpose."""
    values = {
        "id": receipt.receipt_id, "ticket_key": receipt.ticket_key,
        "run_id": receipt.run_id, "acceptance_item": receipt.acceptance_item,
        "assignment_id": receipt.assignment_id,
        "provider_kind": receipt.provider_kind,
        "provider_id": receipt.provider_id, "origin": receipt.origin,
        "input_hash": receipt.input_hash,
        "artifact_hash": receipt.artifact_hash,
        "tree_hash": receipt.tree_hash,
        "observed_tree_hash": receipt.observed_tree_hash,
        "terminal_status": receipt.terminal_status,
        "verified_tree": receipt.verified_tree, "usage_id": receipt.usage_id,
        "usage_state": getattr(receipt, "usage_state", None) or "unknown",
        "issued_by": receipt.issued_by, "issued_at": receipt.issued_at,
        "evidence_hash": digest,
    }
    conn.execute("INSERT INTO receipts(%s) VALUES(%s)"
                 % (", ".join(ROW_COLUMNS), ", ".join("?" * len(ROW_COLUMNS))),
                 tuple(values[name] for name in ROW_COLUMNS))


# ---------------------------------------------------------------------------
# The store.
# ---------------------------------------------------------------------------

class ReceiptStore:
    """LED-3 on the ledger's connection: issue, read, validate."""

    def __init__(self, ledger):
        conn = ledger.connection() if hasattr(ledger, "connection") else ledger
        if conn is None or not hasattr(conn, "execute"):
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    "a ReceiptStore is built on the ledger's connection")
        self._ledger = ledger
        self._conn = conn

    def connection(self):
        """The ledger's connection: one store, one open path."""
        return self._conn

    # -- issue -------------------------------------------------------------
    def issue(self, receipt):
        if not isinstance(receipt, ifc.Receipt):
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"an ifc.Receipt is required, not {type(receipt).__name__}")
        self._checked(receipt)
        digest = evidence_hash(receipt)
        with _unit(self._conn, "issue"):
            self._require_fresh(receipt)
            self._ledger.append(self._conn, self._event(receipt, digest), 0)
            _insert_row(self._conn, receipt, digest)
        # only now, after COMMIT returned, is the receipt a fact
        return self.read(receipt.receipt_id)

    def _checked(self, receipt):
        """Every rule that does not need the store, answered before it is touched."""
        for field in ifc.Receipt.EVIDENCE_FIELDS:
            value = getattr(receipt, field, None)
            if not isinstance(value, str) or not value.strip():
                _refuse("issue", ifc.RECEIPT_INCOMPLETE, f"{field} is empty")
            if _has_surrogate(value):
                _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                        f"{field} holds a lone surrogate, which is not text a "
                        f"store can hold")
        if not isinstance(receipt.receipt_id, str) or not receipt.receipt_id.strip():
            _refuse("issue", ifc.RECEIPT_INCOMPLETE, "receipt_id is empty")
        if not TICKET_KEY.fullmatch(receipt.ticket_key):
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"one tracker key per receipt, not {receipt.ticket_key!r}")
        if receipt.provider_kind not in schema.PROVIDER_KINDS:
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"provider_kind {receipt.provider_kind!r} is not one of "
                    f"{schema.PROVIDER_KINDS}")
        if receipt.terminal_status not in schema.RECEIPT_STATUSES:
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"terminal_status {receipt.terminal_status!r} is not one of "
                    f"{schema.RECEIPT_STATUSES}")
        usage_state = getattr(receipt, "usage_state", None) or "unknown"
        if usage_state not in schema.USAGE_STATES:
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"usage_state {usage_state!r} is not one of "
                    f"{schema.USAGE_STATES}: a missing reading is 'unknown', "
                    f"never a zero")
        if usage_state == "reported" and not (receipt.usage_id or "").strip():
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    "usage_id is empty: a reading reported as reported names "
                    "the row it was reported in")
        if receipt.origin == "spool":
            _refuse("issue", ifc.RECEIPT_SPOOL_SUPPLIED,
                    "a spool request asks for a receipt; it never supplies one")
        if receipt.origin not in schema.RECEIPT_ORIGINS:
            _refuse("issue", ifc.RECEIPT_ORIGIN_UNKNOWN,
                    f"{receipt.origin!r} is not one of {schema.RECEIPT_ORIGINS}")
        if receipt.tree_hash != receipt.observed_tree_hash:
            _refuse("issue", ifc.RECEIPT_TREE_MISMATCH,
                    "the receipt's tree is not the tree the governor observed")
        if (receipt.terminal_status == "passed"
                and receipt.verified_tree != receipt.tree_hash):
            _refuse("issue", ifc.RECEIPT_TREE_MISMATCH,
                    "a passed receipt verifies the tree it names")

    def _require_fresh(self, receipt):
        """Every fact this write depends on, read inside its transaction."""
        conn = self._conn
        if conn.execute("SELECT 1 FROM receipts WHERE id=?",
                        (receipt.receipt_id,)).fetchone():
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"receipt_id {receipt.receipt_id!r} is already used")
        if conn.execute("SELECT 1 FROM events WHERE entity_type='receipt' AND "
                        "entity_id=?",
                        (receipt.receipt_id,)).fetchone():
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"receipt_id {receipt.receipt_id!r} already has a ledger "
                    f"event")
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (receipt.ticket_key,)).fetchone() is None:
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"no ticket {receipt.ticket_key!r} to report against")
        if receipt.terminal_status == "passed":
            row = conn.execute(
                "SELECT id FROM receipts WHERE ticket_key=? AND "
                "acceptance_item=? AND tree_hash=? AND terminal_status='passed'",
                (receipt.ticket_key, receipt.acceptance_item,
                 receipt.tree_hash)).fetchone()
            if row is not None:
                _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                        f"one passed receipt per ticket, item and tree: "
                        f"{row[0]!r} already covers this one")

    def _event(self, receipt, digest):
        return ifc.Event(
            # the id is derived, so a retry of one receipt is the same event and
            # the ledger refuses it as a duplicate
            event_id="receipt:%s" % receipt.receipt_id,
            kind="receipt", entity_type="receipt",
            entity_id=receipt.receipt_id, at=receipt.issued_at,
            actor=receipt.issued_by, actor_role="governor",
            ticket_key=receipt.ticket_key, run_id=receipt.run_id,
            evidence_hash=receipt.tree_hash,
            payload={"tree_hash": receipt.tree_hash,
                     "observed_tree_hash": receipt.observed_tree_hash,
                     "verified_tree": receipt.verified_tree,
                     "acceptance_item": receipt.acceptance_item,
                     "terminal_status": receipt.terminal_status,
                     "origin": receipt.origin,
                     "assignment_id": receipt.assignment_id,
                     "artifact_hash": receipt.artifact_hash,
                     "evidence_hash": digest})

    # -- read --------------------------------------------------------------
    def read(self, receipt_id):
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            _refuse("read", ifc.ARGUMENT_MISSING, "read names the receipt")
        row = self._row(receipt_id)
        if row is None:
            _refuse("read", ifc.RECEIPT_INCOMPLETE,
                    f"no receipt {receipt_id!r}")
        if self._event_row(receipt_id) is None:
            _refuse("read", ifc.RECEIPT_INCOMPLETE,
                    f"receipt {receipt_id!r} has no ledger event, so it is not "
                    f"a receipt this store wrote")
        return self._receipt(row)

    # -- validate ----------------------------------------------------------
    def validate(self, receipt_id, tree_hash):
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            _refuse("validate", ifc.ARGUMENT_MISSING, "validate names the receipt")
        if not isinstance(tree_hash, str) or not tree_hash.strip():
            _refuse("validate", ifc.ARGUMENT_MISSING, "validate names the tree")
        receipt = self.read(receipt_id)
        event = self._event_row(receipt_id)
        try:
            payload = json.loads(event["payload"] or "{}")
        except ValueError:
            _refuse("validate", ifc.RECEIPT_INCOMPLETE,
                    f"the ledger event for {receipt_id!r} cannot be read, so "
                    f"the tree it holds is unknown")
        if not isinstance(payload, dict):
            _refuse("validate", ifc.RECEIPT_INCOMPLETE,
                    f"the ledger event for {receipt_id!r} holds no record")
        if (event["evidence_hash"] != receipt.tree_hash
                or payload.get("tree_hash") != receipt.tree_hash):
            _refuse("validate", ifc.RECEIPT_TREE_MISMATCH,
                    f"the ledger holds another tree for {receipt_id!r}")
        if receipt.tree_hash != tree_hash:
            _refuse("validate", ifc.RECEIPT_TREE_MISMATCH,
                    f"{receipt_id!r} is for another tree than {tree_hash!r}")
        return receipt

    # -- rows --------------------------------------------------------------
    def _row(self, receipt_id):
        try:
            return self._conn.execute("SELECT * FROM receipts WHERE id=?",
                                      (receipt_id,)).fetchone()
        except sqlite3.Error as exc:
            raise _store_refusal("read", exc) from None

    def _event_row(self, receipt_id):
        try:
            return self._conn.execute(
                "SELECT * FROM events WHERE entity_type='receipt' AND "
                "entity_id=? ORDER BY seq DESC LIMIT 1",
                (receipt_id,)).fetchone()
        except sqlite3.Error as exc:
            raise _store_refusal("validate", exc) from None

    @staticmethod
    def _receipt(row):
        return ifc.Receipt(
            receipt_id=row["id"], ticket_key=row["ticket_key"],
            acceptance_item=row["acceptance_item"],
            assignment_id=row["assignment_id"],
            provider_kind=row["provider_kind"], provider_id=row["provider_id"],
            origin=row["origin"], input_hash=row["input_hash"],
            artifact_hash=row["artifact_hash"], tree_hash=row["tree_hash"],
            observed_tree_hash=row["observed_tree_hash"],
            terminal_status=row["terminal_status"],
            verified_tree=row["verified_tree"], issued_by=row["issued_by"],
            issued_at=row["issued_at"], run_id=row["run_id"],
            usage_state=row["usage_state"], usage_id=row["usage_id"],
            evidence_hash=row["evidence_hash"])
