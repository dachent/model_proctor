#!/usr/bin/env python3
"""receipt_store — LED-3 on `control.db`: a receipt and its ledger event.

What a receipt is
=================
A receipt records what the governor itself observed for **one acceptance item**
on **one tree**: the #121 evidence fields (assignment, provider, input and
artifact hashes, terminal status, verified tree, usage). One call, one check,
used by both readers:

  * `read()` and `validate()` recompute the row's `evidence_hash` from the row
    and require it to equal the stored one **and** the one in the receipt's
    ledger event; the receipt must have exactly one event of kind `receipt`, and
    that one is its record — a later event of another kind on the same entity
    (an anchor note, a refusal logged under it) is not part of it. Its payload
    must agree with the row on tree, observed tree, verified tree, terminal
    status, ticket, acceptance item, origin, assignment and artifact. A row altered behind the
    guards, an event of another kind, a second receipt event, an event that
    disagrees — each is refused and named. None of them reads as absent, and
    none of them reads as valid.
  * `validate()` then compares that tree with the tree the caller is about to
    act on (`receipt_tree_mismatch`).

Who writes, and what the store can and cannot prove
===================================================
Receipts are the governor's record. `origin` is a closed list and `spool` is
refused, so a spool request can ask for a receipt and never supply one. **Every
other origin is declared by the caller**: a store inside the governor's process
cannot tell the governor from a process that opened the same database and said
"governor". What stops an agent is that it cannot open the store — the state
directory and `control.db` are the governor's (3.4's D3 row, S1a's path rule and
its direct-write probe, S7a's runtime). What this module adds is only what a
store can check: an origin in the list, and an `issued_by` that does not
contradict it (an origin that means "the governor observed this" must name the
governor's identity, never a lane or an agent).

The tree is git's, not ours (LED-3 R23)
=======================================
LED-3 R23 says a tracked file is hashed as its **committed blob**. So this
module builds no tree hash of its own: `tree_id()` returns git's own tree id
(`git rev-parse <revision>^{tree}`) for a clean checkout, and `tracked_file_hash()`
returns the sha256 of the blob git has for one path. That covers line endings
where git decides them (two clones, one checkout with CRLF and one with LF, give
one id), and it also covers file modes, binary damage, rename versus add, and a
path containing a newline — all of which a digest list joined by newlines can
confuse. `exact_hash()` and `file_hash()` stay for generated and custody files,
byte for byte, because those files are not in git at all.

Two lines for consumers
=======================
1. `validate()` returns **failed** receipts too: it checks the record, not the
   outcome. Read `terminal_status` before treating a receipt as a pass.
2. A success inside a transaction the caller opened is **provisional**: the row
   and its event are released into the caller's transaction, and they exist only
   if that transaction commits. Open your own transaction and let this store be
   the only work in it when you need a durable receipt.

Who opens the connection
========================
The caller's ledger does (`Ledger.connection()`); nothing here opens a store of
its own. The transaction is made here because `interfaces.py` fixes
`Ledger.append` as "made inside the caller's transaction, so P03, P04, P07 and
P12 never depend on P02's private API" — the ledger has no public unit yet (the
lane report records that wish).

Refusals
========
Every `sqlite3` error becomes a documented refusal: `lock_held` for a busy or
locked store, `schema_refused` for a store that cannot be written,
`receipt_exists` for a receipt id already used or a second passed receipt for
one ticket, item and tree, and `receipt_incomplete` for a constraint the
arguments break. Success is reported only after `COMMIT` returned.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import interfaces as ifc
import ledger as ledger_mod
import state_schema as schema
import sweeper

INTERFACE = "ReceiptStore"

# The controls this module ships; core/control_registry.py scans this tuple.
CONTROLS = (
    "ctl-receipt-store-receipt-tree-mismatch",
    "ctl-led-3-receipts",
    "ctl-receipt-store-receipt-exists",
    "ctl-receipt-exists",
    "ctl-receipt-store-receipt-incomplete",
    "ctl-receipt-fields",
    "ctl-receipt-missing-field",
    "ctl-receipt-store-receipt-spool-supplied",
    "ctl-receipt-spool-supplied",
    "ctl-receipt-store-receipt-origin-unknown",
    "ctl-receipt-store-plumbing",
    "ctl-receipt-store-argument-missing",
    "ctl-receipt-store-lock-held",
)

# The identifier shape S2.md settles for a spool name, used here for the one
# tracker key a receipt may name: a receipt for 17 tickets (lesson #23) is not a
# receipt for one acceptance item.
TICKET_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TREE_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# The identities an origin that means "the governor observed this" may name.
# A lane, a session or an agent is not one of them (AUT-2: a lane is not the
# owner and not the governor); whether such a process can reach the store at all
# is S1a/S7a's question, not this module's.
GOVERNOR_ISSUERS = ("governor", "svc-bvh-gov")
GOVERNOR_ORIGINS = ("governor", "trusted_command", "code_host_run")

# The columns the store writes, in one place: the rebuild recipe in S2.md needs
# the writable column list of a table, and the tests write a row behind the
# store's back to prove the readers do not trust it.
ROW_COLUMNS = ("id", "ticket_key", "run_id", "acceptance_item", "assignment_id",
               "provider_kind", "provider_id", "origin", "input_hash",
               "artifact_hash", "tree_hash", "observed_tree_hash",
               "terminal_status", "verified_tree", "usage_id", "usage_state",
               "issued_by", "issued_at", "evidence_hash")

# The columns an evidence hash covers: the row, without the hash itself.
HASH_COLUMNS = tuple(name for name in ROW_COLUMNS if name != "evidence_hash")

# What the ledger event must agree with the row on (its payload fields).
PAYLOAD_FIELDS = (("tree_hash", "tree_hash"),
                  ("terminal_status", "terminal_status"),
                  ("ticket_key", "ticket_key"),
                  ("acceptance_item", "acceptance_item"),
                  ("origin", "origin"),
                  ("observed_tree_hash", "observed_tree_hash"),
                  ("verified_tree", "verified_tree"),
                  ("assignment_id", "assignment_id"),
                  ("artifact_hash", "artifact_hash"))


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _has_surrogate(text):
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def _check_text(call, name, value, required=False,
                code=ifc.RECEIPT_INCOMPLETE):
    """An identifier a store can hold exactly: no lone surrogate, no NUL."""
    if value is None:
        if required:
            _refuse(call, code, f"{name} is required")
        return None
    if not isinstance(value, str):
        _refuse(call, code,
                f"{name} must be text, not {type(value).__name__}")
    if required and not value.strip():
        _refuse(call, code, f"{name} is empty")
    if _has_surrogate(value):
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"{name} holds a lone surrogate, which is not text a store can "
                f"hold")
    if "\x00" in value:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"{name} holds a NUL, which is not text a store can hold")
    return value


def _check_path(call, path):
    """A path a file or git call can take: text, no NUL, no lone surrogate."""
    if not isinstance(path, (str, os.PathLike)):
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"not a path: {type(path).__name__}")
    text = os.fspath(path)
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    "a path that is not UTF-8 text cannot be named")
    return _check_text(call, "path", str(text), required=True)


# ---------------------------------------------------------------------------
# The hash rule (LED-3 R23): git's tree, and exact bytes for what git does not
# hold.
# ---------------------------------------------------------------------------

def exact_hash(data):
    """A generated or custody file's hash: the exact bytes kept, never normalised."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    else:
        _refuse("exact_hash", ifc.RECEIPT_INCOMPLETE,
                f"not text or bytes: {type(data).__name__}")
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    """One generated or custody file's digest: its exact bytes.

    A path that is itself a reparse point is refused, not read through: measuring
    the link measures the target (`sweeper.is_reparse_point`, S1b's — a junction
    is not a symlink to `os.path.islink`). A *walk* below a link is the walker's
    job, and `core/sweeper.py` is the walker that refuses one.
    """
    text = _check_path("file_hash", path)
    if sweeper.is_reparse_point(text):
        _refuse("file_hash", ifc.RECEIPT_INCOMPLETE,
                f"reparse point, never read through: {text}")
    try:
        with open(text, "rb") as handle:
            data = handle.read()
    except (OSError, ValueError) as exc:
        _refuse("file_hash", ifc.RECEIPT_INCOMPLETE,
                f"unreadable, so it cannot be hashed: {type(exc).__name__}: {exc}")
    return exact_hash(data)


def _git(where, *args, env=None, data=None, text=True):
    """The one way every git call is made (LED-3 R23).

    No `GIT_*` variable the caller happens to have set (a `GIT_DIR`, a
    `GIT_WORK_TREE`, a `GIT_INDEX_FILE` left over from another repository), no
    replace refs (`--no-replace-objects`), and `-C <where>`: the caller passes
    the work tree's top level, so a subdirectory cannot be a different tree.
    Returns `None` when git refuses the command; a refusal when it cannot run.
    """
    base = {key: value for key, value in os.environ.items()
            if not key.startswith("GIT_")}
    base.update(env or {})
    try:
        result = subprocess.run(
            # a sparse checkout's index carries `skip-worktree`, which `read-tree`
            # would copy into the fresh index and `add -A` would then honour, so a
            # file missing or altered on disk would not be seen: sparse mode is
            # switched off for every call, and the disk is what decides
            ["git", "--no-replace-objects", "-c", "core.sparseCheckout=false",
             "-C", str(where)] + [str(argument) for argument in args],
            input=data, capture_output=True, env=base, text=text, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        _refuse("git", ifc.RECEIPT_INCOMPLETE,
                f"git could not be run: {type(exc).__name__}: {exc}")
    if result.returncode != 0:
        return None
    return result.stdout


def _top_level(call, text):
    """The work tree's top level for `text`, refusing anything but that top."""
    answer = _git(text, "rev-parse", "--show-toplevel",
                  "--is-inside-work-tree")
    if answer is None:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"not a readable git checkout: {text}")
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    if len(lines) != 2 or lines[1] != "true":
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"{text} is not the top level of a work tree")
    here = pathlib.Path(lines[0])
    wanted = pathlib.Path(text)
    try:
        same = (os.path.normcase(os.path.realpath(here))
                == os.path.normcase(os.path.realpath(wanted)))
    except OSError:
        same = False
    if not same:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"{text} is not the top level of its work tree ({here} is); a "
                f"subdirectory or a .git directory is not a checkout")
    return lines[0]


def _submodule_entry(call, top):
    """The first submodule entry of HEAD's tree, or None; refused by name."""
    listing = _git(top, "ls-tree", "-r", "HEAD")
    if listing is None:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"HEAD's tree cannot be listed in {top}")
    for line in listing.splitlines():
        fields = line.split(None, 3)
        if fields and fields[0] == "160000":
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"the tree holds a submodule entry ({fields[3] if len(fields) > 3 else '?'}): "
                    f"a submodule is another repository, so its content is not "
                    f"this tree")
    return None


def tree_id(repo):
    """git's own tree id of the commit a clean checkout holds (LED-3 R23).

    It does not ask git whether the checkout is clean: `git status` honours
    `assume-unchanged`, `skip-worktree`, an inherited `GIT_DIR`/`GIT_WORK_TREE`
    and `--show-untracked-files=no`. It compares **what is on disk**: with a new
    temporary index and a temporary object folder that borrows the repository's
    objects, it reads `HEAD` into the index, adds every file on disk and writes
    the tree; that tree must equal `HEAD^{tree}`. A fresh index knows no flags,
    so a hidden edit is seen, and the repository's own index and objects are not
    touched.

    The tree of another commit is `commit_tree()`, which proves nothing about a
    checkout. Two limits are the caller's: an ignored file (`.gitignore`,
    `.git/info/exclude`) and a clean filter can hide a file from `add -A`, so the
    issuer must hand over a fresh checkout; and a `.gitattributes` filter is the
    repository's own claim about its content.
    """
    text = _check_path("tree_id", repo)
    top = _top_level("tree_id", text)
    # a gitlink is another repository: refused by name, before the disk is read
    _submodule_entry("tree_id", top)
    answer = _git(top, "rev-parse", "HEAD^{tree}", "--git-path", "objects")
    if answer is None:
        _refuse("tree_id", ifc.RECEIPT_INCOMPLETE,
                f"no commit HEAD in {top}")
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    if len(lines) != 2 or not TREE_ID.fullmatch(lines[0]):
        _refuse("tree_id", ifc.RECEIPT_INCOMPLETE,
                f"git answered {lines!r}, which is not a tree id")
    head, objects = lines[0], pathlib.Path(lines[1])
    if not objects.is_absolute():
        objects = pathlib.Path(top) / objects
    temporary = pathlib.Path(tempfile.mkdtemp(prefix="bvh-tree-"))
    try:
        borrowed = temporary / "objects"
        borrowed.mkdir()
        env = {"GIT_INDEX_FILE": str(temporary / "index"),
               "GIT_OBJECT_DIRECTORY": str(borrowed),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects)}
        # `read-tree` seeds the fresh index from HEAD, which is what carries a
        # file mode on a filesystem that has none (Windows: core.fileMode=false);
        # `add -A` then takes every path's content from the disk, so a flag the
        # repository set is not honoured and a deleted file is gone. The written
        # tree is therefore "the disk, with HEAD's modes".
        for argument in (("read-tree", "HEAD"), ("add", "-A", ".")):
            if _git(top, *argument, env=env) is None:
                _refuse("tree_id", ifc.RECEIPT_INCOMPLETE,
                        f"git {argument[0]} failed in {top}")
        written = _git(top, "write-tree", env=env)
        if written is None:
            _refuse("tree_id", ifc.RECEIPT_INCOMPLETE,
                    f"git write-tree failed in {top}")
        written = written.strip()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    if written != head:
        _refuse("tree_id", ifc.RECEIPT_INCOMPLETE,
                f"the checkout is dirty: what is on disk ({written}) is not "
                f"HEAD's tree ({head}); a receipt is for the tree that was "
                f"checked out")
    return head


def commit_tree(repo, revision):
    """The tree of one commit, whoever made it.

    This **proves nothing about a checkout**: it is the tree git records for
    `revision`, which may be any commit in the repository, and no file on disk is
    read. Callers that need "the tree that is checked out" use `tree_id()`.
    """
    text = _check_path("commit_tree", repo)
    _check_text("commit_tree", "revision", revision, required=True)
    top = _top_level("commit_tree", text)
    value = _git(top, "rev-parse", "--verify", "%s^{tree}" % revision)
    if value is None:
        _refuse("commit_tree", ifc.RECEIPT_INCOMPLETE,
                f"no commit {revision!r} in {top}")
    value = value.strip()
    if not TREE_ID.fullmatch(value):
        _refuse("commit_tree", ifc.RECEIPT_INCOMPLETE,
                f"git answered {value!r}, which is not a tree id")
    return value


def tracked_file_hash(repo, revision, path):
    """The sha256 of the committed blob git holds for one tracked path (R23).

    A CRLF checkout and an LF one give one hash, because the blob is what was
    committed, not what the checkout did to it. Like `commit_tree()`, this reads
    the repository, not the disk: the caller that needs the checkout uses
    `tree_id()`.
    """
    text = _check_path("tracked_file_hash", repo)
    _check_text("tracked_file_hash", "revision", revision, required=True)
    name = _check_path("tracked_file_hash", path)
    top = _top_level("tracked_file_hash", text)
    data = _git(top, "cat-file", "blob", "%s:%s" % (revision, name),
                text=False)
    if data is None:
        _refuse("tracked_file_hash", ifc.RECEIPT_INCOMPLETE,
                f"no tracked file {name!r} at {revision!r}")
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# The evidence hash: the row, as the store writes it.
# ---------------------------------------------------------------------------

def row_values(row):
    """The values an evidence hash is computed from, in their stored form."""
    return {name: row[name] for name in HASH_COLUMNS}


def receipt_values(receipt):
    """The values a receipt will be stored as (an absent usage is `unknown`)."""
    return {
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


def values_hash(values):
    """The canonical hash of one row's values: no `repr`, no locale, no clock."""
    body = json.dumps({name: values.get(name) for name in HASH_COLUMNS},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def evidence_hash(receipt):
    """The hash of the row a receipt becomes, computed by the store.

    A caller's own `evidence_hash` is a claim, not evidence: the store hashes
    the fields it is about to write, in the normalised form it writes them, so a
    row changed afterwards no longer matches its own hash and is refused.
    """
    return values_hash(receipt_values(receipt))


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
                    INTERFACE, call, ifc.RECEIPT_EXISTS,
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
    values = receipt_values(receipt)
    values["evidence_hash"] = digest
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
            _check_text("issue", field, getattr(receipt, field, None),
                        required=True)
        _check_text("issue", "receipt_id", receipt.receipt_id, required=True)
        _check_text("issue", "run_id", receipt.run_id)
        _check_text("issue", "usage_id", getattr(receipt, "usage_id", None))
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
        if usage_state == "reported" and not (
                isinstance(receipt.usage_id, str) and receipt.usage_id.strip()):
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    "usage_id is empty: a reading reported as reported names "
                    "the row it was reported in")
        if receipt.origin == "spool":
            _refuse("issue", ifc.RECEIPT_SPOOL_SUPPLIED,
                    "a spool request asks for a receipt; it never supplies one")
        if receipt.origin not in schema.RECEIPT_ORIGINS:
            _refuse("issue", ifc.RECEIPT_ORIGIN_UNKNOWN,
                    f"{receipt.origin!r} is not one of {schema.RECEIPT_ORIGINS}")
        if (receipt.origin in GOVERNOR_ORIGINS
                and receipt.issued_by not in GOVERNOR_ISSUERS):
            _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                    f"origin {receipt.origin!r} means the governor observed "
                    f"this, so issued_by must be one of {GOVERNOR_ISSUERS}, not "
                    f"{receipt.issued_by!r}: an origin is declared by the "
                    f"caller, and this is the one part of the declaration the "
                    f"store can check")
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
            _refuse("issue", ifc.RECEIPT_EXISTS,
                    f"receipt_id {receipt.receipt_id!r} is already used")
        if conn.execute("SELECT 1 FROM events WHERE entity_type='receipt' AND "
                        "entity_id=?",
                        (receipt.receipt_id,)).fetchone():
            _refuse("issue", ifc.RECEIPT_EXISTS,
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
                try:
                    self._verified(row[0], "issue")
                except ifc.InterfaceRefused as exc:
                    # the row that holds the slot is not a receipt: the store
                    # says which one and what to do, instead of a generic refusal
                    _refuse("issue", ifc.RECEIPT_INCOMPLETE,
                            f"one passed receipt per ticket, item and tree, and "
                            f"{row[0]!r} holds this one — but that row is not a "
                            f"receipt ({exc.detail}). The store is altered: "
                            f"restore it from the last backup (S2's restore "
                            f"drill, S7b's), record the alteration as an "
                            f"incident, and issue the receipt again. A second "
                            f"passed receipt for one tree is never written over "
                            f"one that does not verify.")
                _refuse("issue", ifc.RECEIPT_EXISTS,
                        f"one passed receipt per ticket, item and tree: "
                        f"{row[0]!r} already covers this one")

    def _event(self, receipt, digest):
        values = receipt_values(receipt)
        payload = {name: values[column] for name, column in PAYLOAD_FIELDS}
        payload["evidence_hash"] = digest
        return ifc.Event(
            # the id is derived, so a retry of one receipt is the same event and
            # the ledger refuses it as a duplicate
            event_id="receipt:%s" % receipt.receipt_id,
            kind="receipt", entity_type="receipt",
            entity_id=receipt.receipt_id, at=receipt.issued_at,
            actor=receipt.issued_by, actor_role="governor",
            ticket_key=receipt.ticket_key, run_id=receipt.run_id,
            evidence_hash=receipt.tree_hash, payload=payload)

    # -- the one check a reader makes --------------------------------------
    def _verified(self, receipt_id, call):
        """The receipt only when its row and its ledger event are one record."""
        row = self._row(receipt_id, call)
        if row is None:
            _refuse(call, ifc.RECEIPT_INCOMPLETE, f"no receipt {receipt_id!r}")
        recomputed = values_hash(row_values(row))
        if recomputed != row["evidence_hash"]:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"the row of {receipt_id!r} does not describe itself: it "
                    f"carries {row['evidence_hash']!r} and hashes to "
                    f"{recomputed!r} — an altered row is refused, and the store "
                    f"is restored, never patched")
        events = self._receipt_events(receipt_id, call)
        if not events:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"receipt {receipt_id!r} has no ledger event of kind "
                    f"'receipt', so it is not a receipt this store wrote")
        if len(events) > 1:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"receipt {receipt_id!r} has {len(events)} receipt events; "
                    f"one receipt is one event")
        # `events` holds the receipt's own kind only, in seq order, so this is
        # the last receipt event for this id. An event of another kind on the
        # same entity (an anchor note, a refusal logged under it) is not part of
        # this record and does not make the receipt unreadable.
        event = events[-1]
        if event["evidence_hash"] != row["tree_hash"]:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"the ledger event of {receipt_id!r} holds another tree")
        payload = _payload(call, event, receipt_id)
        if payload.get("evidence_hash") != recomputed:
            _refuse(call, ifc.RECEIPT_INCOMPLETE,
                    f"the ledger event of {receipt_id!r} holds another evidence "
                    f"hash than its row")
        for name, column in PAYLOAD_FIELDS:
            if payload.get(name) != row[column]:
                _refuse(call, ifc.RECEIPT_INCOMPLETE,
                        f"the ledger event of {receipt_id!r} disagrees with its "
                        f"row on {name}")
        return self._receipt(row)

    # -- read --------------------------------------------------------------
    def read(self, receipt_id):
        _check_text("read", "receipt_id", receipt_id, required=True,
                    code=ifc.ARGUMENT_MISSING)
        return self._verified(receipt_id, "read")

    # -- validate ----------------------------------------------------------
    def validate(self, receipt_id, tree_hash):
        _check_text("validate", "receipt_id", receipt_id, required=True,
                    code=ifc.ARGUMENT_MISSING)
        _check_text("validate", "tree_hash", tree_hash, required=True,
                    code=ifc.ARGUMENT_MISSING)
        receipt = self._verified(receipt_id, "validate")
        if receipt.tree_hash != tree_hash:
            _refuse("validate", ifc.RECEIPT_TREE_MISMATCH,
                    f"{receipt_id!r} is for another tree than {tree_hash!r}")
        return receipt

    # -- rows --------------------------------------------------------------
    def _row(self, receipt_id, call):
        try:
            return self._conn.execute("SELECT * FROM receipts WHERE id=?",
                                      (receipt_id,)).fetchone()
        except sqlite3.Error as exc:
            raise _store_refusal(call, exc) from None

    def _receipt_events(self, receipt_id, call):
        try:
            return self._conn.execute(
                "SELECT * FROM events WHERE entity_type='receipt' AND "
                "entity_id=? AND kind='receipt' ORDER BY seq",
                (receipt_id,)).fetchall()
        except sqlite3.Error as exc:
            raise _store_refusal(call, exc) from None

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


def _payload(call, event, receipt_id):
    """The event's payload as a record; an unreadable one is 'unknown', not ''."""
    try:
        payload = json.loads(event["payload"] or "{}")
    except ValueError:
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"the ledger event of {receipt_id!r} cannot be read, so what it "
                f"holds is unknown")
    if not isinstance(payload, dict):
        _refuse(call, ifc.RECEIPT_INCOMPLETE,
                f"the ledger event of {receipt_id!r} holds no record")
    return payload


# -- one scene, for a control seed ------------------------------------------
#
# The registry enters a module through its own `__main__`, so the store carries
# the scene runner the bar's CLI uses too: one builder of a receipt, one store.

SCENE_OK = 0
SCENE_REFUSED = 1


def stated(fields, key, default):
    """The scene's value when it states the key, its own default when it does not."""
    return str(fields[key]) if key in fields else str(default)


def scene_receipt(row, index):
    """The `ifc.Receipt` one row of a scene describes."""
    fields = dict(row or {})
    tree = str(fields.get("tree_hash") or "tree-head")
    return ifc.Receipt(
        receipt_id=stated(fields, "id", "R-%d" % index),
        ticket_key=stated(fields, "ticket_key", "PROJ-1"),
        acceptance_item=stated(fields, "acceptance_item", "row %d" % index),
        assignment_id=stated(fields, "assignment_id", "A-%d" % index),
        provider_kind=stated(fields, "provider_kind", "session"),
        provider_id=stated(fields, "provider_id", "sid"),
        origin=stated(fields, "origin", "governor"),
        input_hash=stated(fields, "input_hash", "in"),
        artifact_hash=stated(fields, "artifact_hash", "art"),
        tree_hash=tree,
        observed_tree_hash=str(fields.get("observed_tree_hash") or tree),
        terminal_status=str(fields.get("terminal_status") or "passed"),
        verified_tree=str(fields.get("verified_tree") or tree),
        issued_by=stated(fields, "issued_by", "governor"),
        issued_at=stated(fields, "issued_at", "2026-12-24T10:00:00Z"))


def scene_store():
    """A control store in a temporary folder, with its incidents imported."""
    import incidents_migrate
    folder = tempfile.mkdtemp(prefix="bvh-scene-")
    with open(os.path.join(folder, "incidents.json"), "w",
              encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"schema": "bvh.incidents/v1",
                                 "incidents": []}))
    conn = schema.open_control(os.path.join(folder, "control.db"), create=True)
    incidents_migrate.import_json(conn)
    return folder, conn


def scene_emit(document):
    """One JSON document on stdout: what a seed reads its code from."""
    sys.stdout.write(json.dumps(document, sort_keys=True) + "\n")
    sys.stdout.flush()


def scene(argv=None):
    """One scene through the store's own surface: `--scene <file>`.

    `mode` is `issue` (each row issued in turn) or `read` (one id read back).
    `no_store` drops the receipts table first and `issue_null` hands `issue` no
    receipt at all, so the store's own plumbing answers. A refusal prints its
    code and exits 1; nothing is caught that the store does not name.
    """
    import argparse
    parser = argparse.ArgumentParser(description="one scene through ReceiptStore")
    parser.add_argument("--scene", required=True)
    args = parser.parse_args(argv)
    with open(args.scene, encoding="utf-8") as handle:
        body = json.load(handle)
    if not isinstance(body, dict):
        scene_emit({"ok": False, "code": "request_invalid"})
        return SCENE_REFUSED
    folder, conn = scene_store()
    holder = None
    try:
        conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?,?,?,?,?)",
            ("PROJ-1", "a ticket", "CODING", "2026-12-21T00:00:00",
             "2026-12-21T00:00:00"))
        conn.commit()
        store = ReceiptStore(ledger_mod.Ledger(conn=conn))
        mode = str(body.get("mode") or "read")
        if body.get("busy"):
            import sqlite3
            conn.execute("PRAGMA journal_mode=DELETE")
            holder = sqlite3.connect(os.path.join(folder, "control.db"),
                                     timeout=0.1, isolation_level=None)
            holder.execute("BEGIN EXCLUSIVE")
            holder.execute(
                "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
                "actor, actor_role, revision_before, revision_after, payload, "
                "prev_hash, chain_hash) VALUES('hold',0,'2026-12-21T00:00:00Z',"
                "'hold','x','x','s5','governor',0,0,'{}','','')")
        if body.get("no_store"):
            conn.execute("DROP TABLE receipts")
            conn.commit()
        if body.get("issue_null"):
            try:
                store.issue(None)
            except Exception as exc:                # noqa: BLE001 - one refusal
                scene_emit({"ok": False, "code": getattr(exc, "code",
                                                         "adapter_unknown")})
                return SCENE_REFUSED
        if mode == "issue":
            rows = list(body.get("receipts") or ())
            for index, row in enumerate(rows, start=1):
                try:
                    store.issue(scene_receipt(row, index))
                except Exception as exc:            # noqa: BLE001 - one refusal
                    scene_emit({"ok": False,
                                "code": getattr(exc, "code", "adapter_unknown"),
                                "detail": str(getattr(exc, "detail", ""))[:200]})
                    return SCENE_REFUSED
            scene_emit({"ok": True, "issued": len(rows)})
            return SCENE_OK
        one = None
        want = str(body["id"]) if "id" in body else "R-1"
        try:
            one = store.read(want)
        except Exception as exc:                    # noqa: BLE001 - one refusal
            scene_emit({"ok": False, "code": getattr(exc, "code",
                                                     "adapter_unknown"),
                        "detail": str(getattr(exc, "detail", ""))[:200]})
            return SCENE_REFUSED
        scene_emit({"ok": True, "receipt": one.receipt_id,
                    "tree_hash": one.tree_hash})
        return SCENE_OK
    finally:
        if holder is not None:
            try:
                holder.execute("ROLLBACK")
            except Exception:                       # noqa: BLE001
                pass
            holder.close()
        conn.close()
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(scene())
