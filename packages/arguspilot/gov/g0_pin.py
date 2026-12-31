#!/usr/bin/env python3
"""g0_pin — the owner's G0 manifest at the repo, ref and SHA it was pushed to.

AUT-2 (design/HARNESS_V3_PLAN.md:162, 4.3 row 18): "the 12 step scopes and the
rulings of 7.1 are recorded by a manifest in the commit you push at G0 … the
manifest that counts is the one blob at the repo, ref and commit SHA, with the
pushing account, that the code host recorded for that push; it is pinned in the
G0 probe and S2 reads it again from the host". The two importers that record it
exist (`core/ledger.py`'s `Ledger.import_manifest`, `core/grant_register.py`'s
`AuthorityRegister.import_rulings`) and had no caller: this module is that one
caller, and `scripts/pin_g0.py` is the operator's command over it.

**A project that has a manifest at its base and no pin is held, not free.** A
base that holds no manifest goes on as today -- nothing to pin, the store's
rulings alone judge -- and says so in the tick's own named facts.

Stdlib only, Python 3.10.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
for _path in (os.path.join(_REPO, "core"), _PKG, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "G0Pin"
#: This module owns no control of its own: it imports the pin (AUT-2) and the
#: gate's held state reuses the ruling's own code.
CONTROLS = ()
#: The manifest's one path, as the ledger states it.
MANIFEST = "docs/g0/manifest.json"


class PinRefused(RuntimeError):
    """A pin that cannot be made or read, named."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s.%s refused (%s): %s"
                         % (INTERFACE, call, code, self.detail))


def _text(call, name, value):
    if not isinstance(value, str) or not value.strip():
        raise PinRefused(call, ifc.ARGUMENT_MISSING, "%s is required" % name)
    return value.strip()


class _Unit:
    """One transaction for the pin and its rulings: neither without the other.

    The ledger's and the register's units become savepoints inside this one, so
    a read that fails after the manifest was written rolls the manifest row and
    its event back too. A crash between the two imports therefore leaves no pin
    at all -- the state that made a tick work with 0 of the 9 G0 rulings.
    """

    def __init__(self, conn):
        self.conn = conn
        self.own = not conn.in_transaction
        self.name = None

    def __enter__(self):
        if self.own:
            self.conn.execute("BEGIN IMMEDIATE")
        else:
            self.name = "bvh_g0_pin"
            self.conn.execute("SAVEPOINT %s" % self.name)
        return self

    def __exit__(self, kind, exc, trace):
        if exc is None:
            if self.own:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("RELEASE %s" % self.name)
        elif self.own:
            self.conn.execute("ROLLBACK")
        elif self.conn.in_transaction:
            self.conn.execute("ROLLBACK TO %s" % self.name)
            self.conn.execute("RELEASE %s" % self.name)
        return False


def pin(ledger, register, host, repo, ref, sha, pusher=None):
    """Import the manifest blob at `sha` and its rulings; the record of both.

    The ledger's importer reads the blob at the SHA (never a branch name) and
    records each scope's own hash; the register's importer stores the 7.1
    rulings of the same blob. Both are **one unit**: a failure between them
    rolls the pin back, because a pin without its rulings is not a pin. The
    pushing account is recorded when the host states one (`pusher`), and the
    returned record says whether it did (`pusher_recorded`). A second import of
    the same pin is a no-op.
    """
    repo = _text("pin", "repo", repo)
    ref = _text("pin", "ref", ref)
    sha = _text("pin", "sha", sha)
    if host is None:
        raise PinRefused("pin", ifc.ARGUMENT_MISSING,
                         "no code host to read the manifest from")
    conn = ledger.connection()
    # M-6 (AUT-2 R21): the pin is the ONE blob at the repo, ref and commit the
    # host recorded for the owner's push. A second commit -- a rewrite with the
    # same bytes included -- is not that push, and is refused by name before
    # anything is written, so the store never holds two rows a reader could
    # choose between.
    held = conn.execute("SELECT repo, ref, sha FROM g0_manifest ORDER BY rowid "
                        "LIMIT 1").fetchone()
    if held is not None and str(held["sha"]) != sha:
        raise PinRefused("pin", ifc.SCHEMA_REFUSED,
                         "the store is already pinned at %s (%s@%s); %s is "
                         "another commit and a G0 pin is the one blob the code "
                         "host recorded (AUT-2 R21): a changed scope needs a "
                         "new push by the owner at G0, never a second pin"
                         % (held["sha"], held["repo"], held["ref"], sha))
    with _Unit(conn):
        try:
            imported = ledger.import_manifest(conn, host, repo, ref, sha,
                                              pusher=pusher)
        except Exception as exc:               # noqa: BLE001 - one named refusal
            raise PinRefused("pin", getattr(exc, "code", None)
                             or ifc.SCHEMA_REFUSED,
                             "%s: %s" % (type(exc).__name__,
                                         getattr(exc, "detail", None) or exc)
                             ) from None
        try:
            raw = host.read_blob(sha, MANIFEST)
            manifest = json.loads(raw.decode("utf-8")
                                  if isinstance(raw, (bytes, bytearray))
                                  else raw)
            rulings = register.import_rulings(manifest)
        except Exception as exc:               # noqa: BLE001 - one named refusal
            raise PinRefused("pin", getattr(exc, "code", None)
                             or ifc.SCHEMA_REFUSED,
                             "the rulings of %s were not imported: %s: %s"
                             % (sha, type(exc).__name__,
                                getattr(exc, "detail", None) or exc)) from None
    row = register.connection().execute(
        "SELECT id, repo, ref, sha, pusher, pusher_recorded FROM g0_manifest "
        "ORDER BY rowid LIMIT 1").fetchone()
    return {"revision": sha,
            "manifest": imported if isinstance(imported, dict) else {},
            "rulings": len(rulings or ()),
            "pin": dict(row) if row is not None else None}


def _not_found(exc):
    """The host states that the path is not there -- and nothing else does."""
    return bool(getattr(exc, "not_found", False)) or \
        getattr(exc, "status", None) == 404 or \
        getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING


def _exists(host, ref):
    """The held answer when the host does not hold `ref`, or None.

    A 404 for the ref itself is the host stating that the branch is not there
    -- not that the branch holds no manifest. The two answers differ (doubt
    about the base versus a stated absence of the path), so the ref resolves
    before its path history is read.
    """
    read = getattr(host, "read_head", None)
    if not callable(read):
        return None
    try:
        read(str(ref))
    except Exception as exc:                   # noqa: BLE001 - absence or doubt
        if _not_found(exc):
            return ("held", "the ref %r does not exist at the host: a store "
                            "with no G0 pin cannot tell whether it holds the "
                            "owner's manifest" % (ref,))
        return ("held", "the ref %r cannot be read (%s): a store with no G0 "
                        "pin cannot tell whether it holds the owner's manifest"
                        % (ref, getattr(exc, "code", None)
                           or type(exc).__name__))
    return None


def _tip(host, ref):
    """The manifest at `ref`'s tip: held when there, free when stated absent."""
    try:
        host.read_blob(str(ref), MANIFEST)
    except Exception as exc:                   # noqa: BLE001 - absence or doubt
        if _not_found(exc):
            return ("free", "the store holds no G0 pin and %s holds no %s at "
                            "its tip: no scope text was approved, and the "
                            "store's rulings alone judge" % (ref, MANIFEST))
        return ("held", "%s at %r cannot be read (%s): a store with no G0 pin "
                        "cannot tell whether the base holds the owner's "
                        "manifest" % (MANIFEST, ref,
                                      getattr(exc, "code", None) or
                                      type(exc).__name__))
    return ("held", "%s at %r holds the owner's G0 manifest and the store holds "
                    "no pin: the scopes are not approved here until the pin is "
                    "imported (scripts/pin_g0.py)" % (MANIFEST, ref))


def at_tip(host, ref):
    """("held"|"free", detail): the protected base's manifest, at its tip.

    The scope gate's second question (AUT-2 R24): `main`, the base the owner's
    pin is taken from (`scripts/pin_g0.py`). It is read at the tip -- the base
    the project stands on now, one read -- after the target's own base's
    history was free; the history read is the target's own base question
    (`unpinned`), once per head per tick.
    """
    if host is None or not str(ref or "").strip():
        # C-4 (n120): a store that cannot look is held, not free
        return ("held", "the store holds no G0 pin and no code host or ref is "
                        "stated, so whether the protected base holds the "
                        "owner's manifest cannot be read")
    doubt = _exists(host, ref)
    if doubt is not None:
        return doubt
    return _tip(host, str(ref))


def unpinned(host, ref):
    """("held"|"free", detail): the base's manifest, when the store holds no pin.

    R24 (`design/HARNESS_V3_PLAN.md:162`): "S2 takes the first commit on `main`
    that holds the manifest, from the host and not from a local note". The
    question is therefore the base's **history**, not its tip: a manifest the
    base carried at an earlier commit, moved or deleted since, still approves
    nothing here. A host whose own interface states no path history (the frozen
    `CodeHost` does not require one) is read at the tip, the only answer it has.
    A stated absence (404) is `free`; anything else is doubt and `held`.
    """
    if host is None or not str(ref or "").strip():
        # C-4 (n120): a store that cannot look is held, not free -- the tick
        # refuses and names what it could not read
        return ("held", "the store holds no G0 pin and the target states no code "
                        "host or no base ref, so whether the base holds the "
                        "owner's manifest cannot be read")
    doubt = _exists(host, ref)
    if doubt is not None:
        return doubt
    history = getattr(host, "first_commit_with_path", None)
    if callable(history):
        try:
            first = history(str(ref), MANIFEST)
        except Exception as exc:               # noqa: BLE001 - absence or doubt
            if _not_found(exc):
                return ("free", "the store holds no G0 pin and no commit on %r "
                                "holds %s: no scope text was approved, and the "
                                "store's rulings alone judge" % (ref, MANIFEST))
            return ("held", "the history of %s at %r cannot be read (%s): a "
                            "store with no G0 pin cannot tell whether the base "
                            "holds the owner's manifest"
                            % (MANIFEST, ref, getattr(exc, "code", None)
                               or type(exc).__name__))
        sha = str(getattr(first, "sha", None) or first)
        return ("held", "%s holds the owner's G0 manifest at %s on %r and the "
                        "store holds no pin: the scopes are not approved here "
                        "until the pin is imported (scripts/pin_g0.py)"
                        % (MANIFEST, sha, ref))
    return _tip(host, str(ref))
