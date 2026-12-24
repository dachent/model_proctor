#!/usr/bin/env python3
"""anchor — the chain head posted outside this machine, and the read-back that gates it.

The anchor is the one part of the chain that lives outside this machine, so it is
the part a rewritten prefix cannot reach. There is **no newest comment**: a
comment's time and id are not evidence of anything. On every post the governor
reads *all* anchor comments of the configured own account, recomputes the local
chain once, and requires every comment to agree with it at the sequence number
the comment states.

**No network call runs under the write lock.** The tick is split in two by the
lease: the existing remote-write lease (`anchor/tick`) keeps other ticks out, the
tracker is read with **no transaction open**, one short transaction records the
attempt, the post and its read-back run with no transaction open, and a second
short transaction records the outcome. A writer is never blocked for the length
of a network call. The lease's end time is larger than the three adapter calls a
tick can make (see `ANCHOR_LEASE_SECONDS`), so a tick that dies holding it is
reclaimed by the next one once it has expired; a living holder is never
reclaimed, and a second tick at the same moment is refused `lock_held`.

Rules, each with a case that fails when it is removed:

  * **the tracker is the truth and the store must agree with it.** Withhold and
    page on: a comment that does not recompute to the head it states, an own
    anchor comment whose body is not ours, a confirmed row whose stored head is
    not the chain's, a confirmed row whose comment is gone from the tracker, and
    a store whose own rows no longer recompute. A comment that matches the chain
    but has no local row is **not** a deviation: a crash or an outage needs no
    person, because the next tick records its own comment and confirms it.
  * **only our own anchor comments count.** Only keys that start with
    `bvh:anchor-` are read, and the author is checked *before* the body is
    parsed: a comment by another account is reported once and never withheld on,
    and an ordinary `bvh:rw-…` comment is none of this module's business.
  * **a deviation is set aside only by an explicit, recorded act.**
    `accept_restored()` names who and why and stores the deviations seen at that
    moment. Later posts ignore a deviation that is in that list — a repaired one
    simply stops being a deviation — and withhold again on a new or changed one.
    The act is named in **one** comment, the next one, not in every later one.
  * **a write that did not land is retried, not mourned.** The `posted` row is
    committed before the tracker is called; a kill, a refusal or an outage
    leaves it `posted` and the next tick settles it by lookup — confirmed when
    the comment is there with the same id, seq and head, failed when it is not.
  * **an empty store reads the tracker before it says "empty".**
  * **an anchor id is never reused** (it carries a uuid part), and a comment
    that comes back with our id and another head is never "confirmed".

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger  # noqa: E402

ANCHOR_ENTITY = "anchor"
ACCEPTANCE_ENTITY = "anchor_acceptance"
ANCHOR_PREFIX = "anchor-"
#: Our comments only: an ordinary remote-write comment carries `bvh:rw-…` and is
#: not this module's business, and a key of another shape is not read at all.
ANCHOR_KEY_PREFIX = ledger.KEY_PREFIX + ANCHOR_PREFIX
#: The remote-write lease that makes one tick the only tick (point 1 of round 3).
ANCHOR_LEASE_SCOPE = "anchor/tick"
#: What an adapter may spend on one call. A tick makes three (read, post,
#: read-back), so the lease has to outlast three of these: a tick that is still
#: inside its timeout is never reclaimed by the next one, and a tick that died
#: is fallen out of within one timeout of its end.
ADAPTER_CALL_TIMEOUT_SECONDS = 30
ANCHOR_LEASE_SECONDS = 3 * ADAPTER_CALL_TIMEOUT_SECONDS + 15
_BODY = re.compile(
    r"^anchor (?P<id>[A-Za-z0-9._:-]+)\n"
    r"seq (?P<seq>[0-9]{1,18})\n"
    r"head (?P<head>[0-9a-f]{64})\n"
    r"(?:acceptance (?P<acceptance>[^\n]+)\n)?"
    r"bvh:(?P<key>[A-Za-z0-9._:-]+)$")
_DEVIATION_KINDS = ("mismatch", "unparsable", "row_head", "missing_confirmed",
                    "broken_chain")


class AnchorPost(NamedTuple):
    """What one post attempt did, and the heads it compared on the way."""

    state: str                  # empty | posted | confirmed | withheld | failed
    anchor_id: str
    seq: int
    head: str
    detail: str
    posted_readback: Optional[str] = None
    tracker_id: Optional[str] = None
    tracker_seq: Optional[int] = None
    tracker_head: Optional[str] = None
    local_seq: Optional[int] = None
    local_head: Optional[str] = None
    deviations: tuple = ()      # what `accept_restored` would set aside


# ---------------------------------------------------------------------------
# The body
# ---------------------------------------------------------------------------

def _line(text):
    """One line, whatever the caller passed (a reason never splits the body)."""
    return " ".join(str(text).split())


def body_for(anchor_id, seq, head, acceptance=None):
    """The comment body: the head, and the key on the last line (4.3a item 7).

    `acceptance` is the recorded act this post carries out -- who, why, how many
    deviations were set aside, and the heads -- and is the line before the key.
    It is written once, on the comment that follows the act.
    """
    lines = ["anchor %s" % anchor_id, "seq %d" % int(seq), "head %s" % head]
    if acceptance is not None:
        lines.append("acceptance %s" % _line(acceptance))
    lines.append(ledger.KEY_PREFIX + anchor_id)
    return "\n".join(lines)


def parse_body(body):
    """(anchor id, seq, head, acceptance) from a body, or None when not ours."""
    if not isinstance(body, str):
        return None
    match = _BODY.match(body.strip())
    if match is None:
        return None
    if match.group("key") != match.group("id"):
        return None
    return (match.group("id"), int(match.group("seq")), match.group("head"),
            match.group("acceptance"))


# ---------------------------------------------------------------------------
# Public calls never answer with a raw error
# ---------------------------------------------------------------------------

def _is_busy(error):
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _guarded(call):
    """A public call answers with a documented refusal, never a raw error."""

    def wrapper(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except (OSError, sqlite3.Error, UnicodeError, ValueError) as exc:
            raise ifc.InterfaceRefused(
                "anchor", call.__name__,
                ifc.LOCK_HELD if _is_busy(exc) else ifc.SCHEMA_REFUSED,
                "%s: %s" % (type(exc).__name__, exc)) from None

    wrapper.__name__ = call.__name__
    wrapper.__doc__ = call.__doc__
    wrapper.__wrapped__ = call
    return wrapper


# ---------------------------------------------------------------------------
# Reading the tracker and the store
# ---------------------------------------------------------------------------

def _same_author(candidate, author):
    """Our own account: as configured, or as the adapter spells it (S2).

    Names are compared case-insensitively because the adapters' are; a comment
    under any other name is not ours, whatever key it carries.
    """
    if candidate == author:
        return True
    if isinstance(candidate, str) and isinstance(author, str):
        return candidate.lower() == author.lower()
    return False


def _anchors_from(comments, author):
    """(ours, foreign, unparsable): key first, then author, then the body."""
    ours = []
    foreign = []
    unparsable = []
    for comment in comments:
        key = getattr(comment, "key", None)
        if not isinstance(key, str) or not key.startswith(ANCHOR_KEY_PREFIX):
            continue
        if not _same_author(getattr(comment, "author_id", None), author):
            # another account's comment: reported, never parsed and never
            # trusted, whatever its body says
            foreign.append(comment)
            continue
        parsed = parse_body(comment.body)
        if parsed is None:
            unparsable.append(comment)
        else:
            ours.append((comment, parsed))
    return ours, foreign, unparsable


def _chain(conn, after=0, heads=None):
    """Every seq's head, recomputed from the rows; None when one is off.

    The first call walks the whole log **with no transaction open**; inside the
    write transaction only the events added since are appended to the result, so
    the lock is held for as few statements as the tick really needs.
    """
    heads = {} if heads is None else heads
    previous = heads[max(heads)] if heads else ledger.EMPTY_HEAD
    try:
        rows = conn.execute("SELECT * FROM events WHERE seq > ? ORDER BY seq",
                            (int(after),)).fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        values = {name: row[name] for name in ledger.INSERT_COLUMNS}
        expected = ledger.chain_hash(row["prev_hash"], values)
        if expected != row["chain_hash"]:
            return None
        if int(row["seq"]) > 1 and row["prev_hash"] != previous:
            return None
        previous = expected
        heads[int(row["seq"])] = expected
    return heads


def _deviations(rows, ours, unparsable, chain):
    """What the tracker states and the store does not: the list, sorted.

    A comment that matches the chain and has no local row is **not** here: a
    crash or an outage leaves exactly that, and the next tick settles it by
    itself (round 3, point 2). Each entry is `(kind, key, seq, head)`.
    """
    if chain is None:
        return [("broken_chain", "", 0, "")]
    found = set()
    for comment in unparsable:
        found.add(("unparsable", str(comment.comment_id), 0, ""))
    stated = set()
    for _comment, parsed in ours:
        anchor_id, seq, head = parsed[0], parsed[1], parsed[2]
        stated.add(anchor_id)
        if chain.get(seq) != head:
            found.add(("mismatch", anchor_id, seq, head))
    for row in rows:
        if row["state"] != "confirmed":
            continue
        seq, head = int(row["events_seq"]), row["chain_head"]
        if chain.get(seq) != head:
            found.add(("row_head", row["id"], seq, head))
        if row["id"] not in stated:
            found.add(("missing_confirmed", row["id"], seq, head))
    for row in rows:
        if row["state"] not in ("posted", "failed"):
            continue
        for _comment, parsed in ours:
            if parsed[0] == row["id"] and (
                    parsed[1] != int(row["events_seq"])
                    or parsed[2] != row["chain_head"]):
                found.add(("row_head", row["id"], int(row["events_seq"]),
                           row["chain_head"]))
    return sorted(found)


def _detail(deviations):
    """The note that names every deviation, in words, with both heads."""
    parts = []
    for kind, key, seq, head in deviations:
        if kind == "broken_chain":
            parts.append("the store's rows do not recompute to their own hashes "
                         "(a change that was not re-chained, or a damaged log)")
        elif kind == "mismatch":
            parts.append("the tracker holds anchor %s stating head %s at seq %d; "
                         "the rows recompute to another head there (a restored "
                         "or rewritten history)" % (key, head, seq))
        elif kind == "unparsable":
            parts.append("the tracker comment %s carries our key but not our "
                         "four lines" % key)
        elif kind == "row_head":
            parts.append("the local anchor row %s names head %s at seq %d; the "
                         "rows recompute to another head there (a changed row "
                         "that was not re-chained)" % (key, head, seq))
        elif kind == "missing_confirmed":
            parts.append("the local anchor row %s (seq %d, head %s) is confirmed "
                         "but the tracker holds no such comment" % (key, seq, head))
    return "; ".join(parts)


def _highest(ours):
    """The comment stating the greatest seq, or None (order never decides)."""
    best = None
    for comment, parsed in ours:
        if best is None or parsed[1] > best[1][1]:
            best = (comment, parsed)
    return best


# ---------------------------------------------------------------------------
# Writing (always inside the tick's short transaction)
# ---------------------------------------------------------------------------

def _next_id(conn, seq):
    """An id that is never reused: the uuid part is what makes that true."""
    return "%s%d-%s" % (ANCHOR_PREFIX, int(seq), uuid.uuid4().hex[:12])


def _record(conn, anchor_id, seq, head, at, poster, state, note=None):
    conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, poster, "
                 "state, note) VALUES(?, ?, ?, ?, ?, ?, ?)",
                 (anchor_id, at or "", int(seq), head, poster, state, note))


def _page(store, anchor_id, at, payload):
    store.append(store.connection(), ifc.Event(
        event_id="page:anchor:%s:1" % anchor_id, kind="page",
        entity_type=ANCHOR_ENTITY, entity_id=anchor_id,
        at=ledger._clock(at), payload=payload), 0)


def _withhold(store, seq, head, at, deviations, poster, tracker=None,
              local=None):
    conn = store.connection()
    reason = _detail(deviations)
    anchor_id = _next_id(conn, seq)
    _record(conn, anchor_id, seq, head, at, poster, "withheld", reason)
    _page(store, anchor_id, at,
          {"reason": reason, "seq": int(seq), "head": head,
           "deviations": [list(item) for item in deviations]})
    return AnchorPost(
        "withheld", anchor_id, seq, head, reason, None,
        tracker_id=tracker[0].comment_id if tracker else None,
        tracker_seq=tracker[1][1] if tracker else None,
        tracker_head=tracker[1][2] if tracker else None,
        local_seq=local[0] if local else None,
        local_head=local[1] if local else None,
        deviations=tuple(deviations))


def _ascii(value):
    """The text the ledger can store, whatever the adapter handed us.

    A lone surrogate, a NUL or anything else that is not text is written as its
    `ascii()` rendering: the page is about a comment, and a comment that cannot
    be stored must not stop the tick (round 4, B4).
    """
    return ascii(value)


def _page_id(comment):
    """A page id from the comment's own bytes, when its id cannot be used."""
    material = ("%s|%s|%s|%s" % (_ascii(getattr(comment, "author_id", None)),
                                 _ascii(getattr(comment, "key", None)),
                                 _ascii(getattr(comment, "at", None)),
                                 _ascii(getattr(comment, "body", None)))
                ).encode("utf-8", "backslashreplace")
    return hashlib.sha256(material).hexdigest()[:32]


def _report_foreign(store, foreign, at):
    """Page once per foreign comment; a repeat reports nothing and posts on."""
    conn = store.connection()
    for comment in foreign:
        raw = getattr(comment, "comment_id", None)
        label = _ascii(raw) if isinstance(raw, str) and raw else _page_id(comment)
        event_id = "page:foreign:%s:1" % label
        if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)
                        ).fetchone() is not None:
            continue
        store.append(conn, ifc.Event(
            event_id=event_id, kind="page", entity_type=ANCHOR_ENTITY,
            entity_id=label, at=ledger._clock(at),
            payload={"reason": "a comment carries our anchor key but another "
                               "author wrote it; reported, not trusted",
                     "author": _ascii(getattr(comment, "author_id", None)),
                     "key": _ascii(getattr(comment, "key", None))}), 0)


def _settle(store, anchor_id, at, state, note):
    store.connection().execute(
        "UPDATE anchors SET state=?, note=? WHERE id=?",
        (state, note, anchor_id))


def _confirm(store, anchor_id, readback, at, note=None, acceptance=None):
    conn = store.connection()
    row = conn.execute("SELECT events_seq, chain_head FROM anchors WHERE id=?",
                       (anchor_id,)).fetchone()
    conn.execute("UPDATE anchors SET state='confirmed', posted_readback=?, "
                 "confirmed_at=?, note=? WHERE id=?",
                 (readback, at or "", note, anchor_id))
    current = store.current_revision(conn, ANCHOR_ENTITY, anchor_id)
    store.append(conn, ifc.Event(
        event_id="anchor:%s:confirmed:%d" % (anchor_id, current + 1),
        kind="anchor", entity_type=ANCHOR_ENTITY, entity_id=anchor_id,
        at=ledger._clock(at),
        payload={"seq": row[0] if row else None,
                 "head": row[1] if row else None,
                 "readback": readback,
                 "acceptance": acceptance}), current)
    if acceptance is not None:
        # the act is named in one comment, this one: the marker says so
        revision = store.current_revision(conn, ACCEPTANCE_ENTITY, acceptance)
        store.append(conn, ifc.Event(
            event_id="named:%s:1" % acceptance, kind="decision",
            entity_type=ACCEPTANCE_ENTITY, entity_id=acceptance,
            at=ledger._clock(at), payload={"named_by": anchor_id,
                                           "comment": readback}), revision)


def _accepted(conn):
    """The latest recorded act, if it still covers every deviation seen now."""
    # the act itself, never its `named:` marker (the marker is a decision on
    # the same entity and carries no list)
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND kind='decision' "
        "AND id LIKE 'acceptance:%' ORDER BY seq DESC LIMIT 1",
        (ACCEPTANCE_ENTITY,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return None
    recorded = tuple(tuple(item) for item in (payload.get("deviations") or ()))
    if not recorded:
        return None
    named = conn.execute("SELECT 1 FROM events WHERE id=?",
                         ("named:%s:1" % payload.get("acceptance_id"),)
                         ).fetchone() is not None
    return dict(payload, recorded=recorded, named=named)


def _covers(accepted, deviations):
    """The act covers a deviation that is in its list, repaired or still there."""
    if accepted is None:
        return False
    return set(tuple(item) for item in deviations) <= set(accepted["recorded"])


# ---------------------------------------------------------------------------
# accept_restored: the explicit act that sets a restored history aside
# ---------------------------------------------------------------------------

def _checked_deviations(deviations, call):
    """The list as stored, or a refusal: a malformed list is never accepted."""
    if not isinstance(deviations, (list, tuple)):
        raise ifc.InterfaceRefused("anchor", call, ifc.REQUEST_INVALID,
                                   "the deviations are a list of rows")
    clean = []
    for item in deviations:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            raise ifc.InterfaceRefused(
                "anchor", call, ifc.REQUEST_INVALID,
                "a deviation is (kind, key, seq, head); %r is not" % (item,))
        kind, key, seq, head = item
        if kind not in _DEVIATION_KINDS:
            raise ifc.InterfaceRefused("anchor", call, ifc.REQUEST_INVALID,
                                       f"{kind!r} is not a deviation kind")
        if not isinstance(key, str) or not isinstance(head, str):
            raise ifc.InterfaceRefused("anchor", call, ifc.REQUEST_INVALID,
                                       "a deviation's key and head are text")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ifc.InterfaceRefused("anchor", call, ifc.REQUEST_INVALID,
                                       "a deviation's seq is a whole number")
        clean.append((kind, key, seq, head))
    return tuple(clean)


def _restored(conn):
    """The unaccepted restore this store holds, or None (4.3 S2 R11)."""
    import resume
    marker = resume.restore_state(conn)
    return marker if marker.get("state") == "unaccepted" else None


def _post_seq(conn, anchor_id):
    """The ledger sequence of the post's own event, or None if it wrote none."""
    row = conn.execute(
        "SELECT MAX(seq) FROM events WHERE entity_type=? AND entity_id=?",
        (ANCHOR_ENTITY, anchor_id)).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else None


@_guarded
def accept_restored(store, withheld, actor, reason, at=None):
    """Record the act that sets aside the deviations seen now.

    `withheld` is the `AnchorPost` the post returned, carrying its deviation
    list. Later posts ignore a deviation that is in that list — one that has been
    repaired simply stops being a deviation — and withhold again on a new or
    changed one. The act needs no local head, so it works for a backup older
    than the first anchor and for a deleted comment alike, and it is never
    automatic.

    A restore whose backup is newer than the last anchor leaves nothing to
    withhold: the tracker holds no longer chain, the post answers `confirmed`
    with no deviation, and the store is short of nothing the outside world knows.
    That post is accepted too (deviations []), but only when this store holds an
    unaccepted restore and the post came after it; the acceptance then holds
    every grant that is active at that moment as OUTCOME_UNKNOWN, in the same
    unit, because the store cannot tell which of them a lost write spent.
    """
    if not isinstance(withheld, AnchorPost) or withheld.state not in (
            "withheld", "confirmed"):
        raise ifc.InterfaceRefused(
            "anchor", "accept_restored", ifc.ARGUMENT_MISSING,
            "an acceptance names a withheld post, or the confirmed post that "
            "followed an accepted restore")
    deviations = _checked_deviations(withheld.deviations, "accept_restored")
    if any(kind == "broken_chain" for kind, _key, _seq, _head in deviations):
        raise ifc.InterfaceRefused(
            "anchor", "accept_restored", ifc.ARGUMENT_MISSING,
            "the store's own log does not recompute; no act sets that aside")
    for name, value in (("actor", actor), ("reason", reason)):
        if not isinstance(value, str) or not value.strip():
            raise ifc.InterfaceRefused("anchor", "accept_restored",
                                       ifc.ARGUMENT_MISSING,
                                       f"an acceptance carries its {name}")
    conn = store.connection()
    # the act's own time is kept in the one UTC spelling: it is read against
    # approvals' created_at, so a word or an offset is refused here (r6, a3)
    at = ledger.utc_text("anchor", "accept_restored", "at", at) or None
    restored = _restored(conn)
    if restored is not None:
        later = _post_seq(conn, withheld.anchor_id)
        if later is None or later <= int(restored.get("restored_seq") or 0):
            raise ifc.InterfaceRefused(
                "anchor", "accept_restored", ifc.ARGUMENT_MISSING,
                f"the post is not later than the restore it would set aside "
                f"({restored.get('drill')}): post again first, so the "
                f"acceptance names a post that saw the restored store")
    if not deviations and restored is None:
        raise ifc.InterfaceRefused(
            "anchor", "accept_restored", ifc.ARGUMENT_MISSING,
            "this withholding saw no deviation to set aside; a store whose own "
            "log does not recompute is not a restored history")
    seq, head = store.chain_head(conn)
    acceptance_id = "acc-%s" % hashlib.sha256(
        ("%s|%s|%s" % (withheld.anchor_id, json.dumps(
            [list(item) for item in deviations], sort_keys=True), actor)
         ).encode("utf-8")).hexdigest()[:16]
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id="acceptance:%s:1" % acceptance_id, kind="decision",
            entity_type=ACCEPTANCE_ENTITY, entity_id=acceptance_id,
            at=ledger._clock(at),
            payload={"acceptance_id": acceptance_id, "actor": actor,
                     "reason": reason, "withheld_id": withheld.anchor_id,
                     "deviations": [list(item) for item in deviations],
                     "count": len(deviations),
                     "post_state": withheld.state,
                     "restore": (restored or {}).get("drill"),
                     "tracker_id": withheld.tracker_id,
                     "tracker_seq": withheld.tracker_seq,
                     "tracker_head": withheld.tracker_head,
                     "local_seq": seq, "local_head": head}), 0)
        if restored is not None:
            import grant_register
            grant_register.hold_active_grants(
                store, conn, ledger._clock(at), restored.get("drill"))
    return acceptance_id


# ---------------------------------------------------------------------------
# The lease: one tick at a time, and no network call under the write lock
# ---------------------------------------------------------------------------

def _database_path(conn):
    """The file behind `main`, or None for a store that is not on disk."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if row[1] == "main" and row[2]:
            return row[2]
    return None


def _identities():
    pid = os.getpid()
    return (ifc.ProcessIdentity(pid, ifc.process_creation_time(pid)),)


def _claim(leases, me, identities, seconds, path=None):
    """The one tick: the existing remote-write lease, or `lock_held`."""
    if path is not None:
        _drain_pending(leases, path)
    try:
        return leases.acquire_remote_write(ANCHOR_LEASE_SCOPE, me, identities,
                                           seconds)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise
        holder = None
        for one in leases.held(ANCHOR_LEASE_SCOPE):
            if one.owner_id != me:
                holder = one
                break
        if holder is None:
            raise
        try:
            # refuses while the holder lives or has not expired: a living tick
            # is never reclaimed, a dead one past its end is. `live` is the
            # lead's process list, not ours: naming ourselves would make the
            # reclaimer look like a live child of the lease it is reclaiming.
            leases.reclaim(holder.lease_id, ())
        except ifc.InterfaceRefused as dead:
            raise ifc.InterfaceRefused(
                "anchor", "post", ifc.LOCK_HELD,
                "another tick holds %s (%s, owner %s ends %s): %s"
                % (ANCHOR_LEASE_SCOPE, holder.lease_id, holder.owner_id,
                   holder.ends_at, dead.detail or dead)) from None
        return leases.acquire_remote_write(ANCHOR_LEASE_SCOPE, me, identities,
                                           seconds)


#: Releases that were refused, kept as (store path, lease id, owner). A
#: governor is long-lived: a store that was busy at the end of one tick would
#: otherwise keep its lease for ever, and every later tick would be `lock_held`.
_PENDING_RELEASES = []


def _release(leases, lease, me, path):
    """Release, whatever happened — and remember a release that was refused.

    The next `_claim` for that store tries the remembered ones first, so one busy
    moment cannot leave a living governor holding its own lease for ever.
    """
    if lease is None:
        return
    try:
        leases.release(lease.lease_id, me)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_NOT_HELD:
            _PENDING_RELEASES.append((str(path), lease.lease_id, me))
    except (OSError, sqlite3.Error):
        _PENDING_RELEASES.append((str(path), lease.lease_id, me))


def _drain_pending(leases, path):
    """Try the releases that were refused before; keep the ones still refused."""
    keep = []
    for store, lease_id, owner in list(_PENDING_RELEASES):
        if str(store) != str(path):
            keep.append((store, lease_id, owner))
            continue
        try:
            leases.release(lease_id, owner)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.LEASE_NOT_HELD:
                keep.append((store, lease_id, owner))
        except (OSError, sqlite3.Error):
            keep.append((store, lease_id, owner))
    _PENDING_RELEASES[:] = keep


# ---------------------------------------------------------------------------
# post
# ---------------------------------------------------------------------------

@_guarded
def post(store, adapter, issue_key, at=None, poster="governor", author=None,
         lease_seconds=ANCHOR_LEASE_SECONDS, leases=None):
    """Read every anchor comment, record the attempt, post, and record the result."""
    if not issue_key or not isinstance(issue_key, str):
        raise ifc.InterfaceRefused("anchor", "post", ifc.ARGUMENT_MISSING,
                                   "an anchor names its tracker issue")
    if not author or not isinstance(author, str):
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.ARGUMENT_MISSING,
            "the anchor must know the account its comments are written as; "
            "without it a comment by another author would be trusted")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)) \
            or lease_seconds <= 0:
        raise ifc.InterfaceRefused("anchor", "post", ifc.ARGUMENT_MISSING,
                                   "the lease needs a positive number of seconds")
    conn = store.connection()
    if conn.in_transaction:
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.LOCK_HELD,
            "the post runs its own short transactions; a caller's transaction "
            "would hold the write lock across the tracker calls")
    path = _database_path(conn)
    if path is None:
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.ARGUMENT_MISSING,
            "the anchor needs a store on disk: its one-tick lease lives in it")
    me = "anchor-%s" % uuid.uuid4().hex[:12]
    identities = _identities()
    owns = leases is None
    if owns:
        leases = lease_store.LeaseStore(path)
    lease = None
    try:
        lease = _claim(leases, me, identities, lease_seconds, path)
        return _tick(store, adapter, issue_key, at, poster, author)
    finally:
        _release(leases, lease, me, path)
        if owns:
            leases.close()


def _tick(store, adapter, issue_key, at, poster, author):
    conn = store.connection()
    # the tracker is read with **no transaction open**, and only after the lease
    # has made this the one tick (round 3, point 1)
    try:
        comments = adapter.read_comments(issue_key)
    except ifc.InterfaceRefused:
        raise
    except Exception as exc:            # S6: any other failure is a refusal too
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.ADAPTER_UNKNOWN,
            "the tracker could not be read: %s: %s"
            % (type(exc).__name__, exc)) from None
    ours, foreign, unparsable = _anchors_from(comments, author)
    heads = _chain(conn)                # S4: outside the write transaction
    naming = None
    acceptance_id = None
    with store.unit(conn):                                   # short: the record
        _report_foreign(store, foreign, at)
        seq, head = store.chain_head(conn)
        rows = conn.execute("SELECT * FROM anchors ORDER BY rowid").fetchall()
        if heads is not None:
            # only the events added since are appended to what was computed
            heads = _chain(conn, max(heads) if heads else 0, heads)
        deviations = _deviations(rows, ours, unparsable, heads)
        accepted = _accepted(conn)
        if deviations and not _covers(accepted, deviations):
            return _withhold(store, seq, head, at, deviations, poster,
                             tracker=_highest(ours), local=(seq, head))
        if seq == 0 and not ours and not rows:
            return AnchorPost("empty", "", 0, ledger.EMPTY_HEAD,
                              "nothing to anchor: the log is empty and the "
                              "tracker holds no anchor", None)
        foreign_row = _foreign_key_holder(rows, comments, author, ours)
        if foreign_row is not None:
            # one of our own rows' keys is held by another author: refuse, name
            # both, and post nothing until it is gone or the configured author
            # fits (round 4, S2)
            raise ifc.InterfaceRefused(
                "anchor", "post", ifc.ARGUMENT_MISSING,
                "the tracker holds %s under %r, not %r; the anchor posts nothing "
                "while that is so"
                % (ledger.KEY_PREFIX + foreign_row[0]["id"],
                   _ascii(getattr(foreign_row[1], "author_id", None)), author))
        _settle_rows(store, rows, ours, at)
        anchor_id = _next_id(conn, seq)
        _record(conn, anchor_id, seq, head, at, poster, "posted")
        if accepted is not None and not accepted.get("named"):
            naming = "%s: %s; %d set aside; old %s -> new %s" % (
                _line(accepted.get("actor")), _line(accepted.get("reason")),
                int(accepted.get("count") or len(accepted["recorded"])),
                str(accepted.get("tracker_head") or ledger.EMPTY_HEAD)[:12],
                str(head)[:12])
            acceptance_id = accepted.get("acceptance_id")

    key = ledger.KEY_PREFIX + anchor_id
    try:
        adapter.comment(issue_key, body_for(anchor_id, seq, head, naming), key)
    except Exception:                 # any adapter failure: look, never guess
        pass
    try:
        again = adapter.read_comments(issue_key)
        back = _find(_anchors_from(again, author)[0], anchor_id)
    except Exception as exc:          # the read-back failed: posted, not a guess
        return _unknown(anchor_id, seq, head,
                        "the read-back failed: %s" % (exc,))
    if back is None:
        other = _same_id_other_author(again, anchor_id, author)
        if other is not None:
            # our id came back under another name: refuse, name both, and do not
            # post the head again (S2). The row is settled in its own unit, so
            # the refusal does not roll that away.
            detail = ("the comment for %s came back as %r, not %r; the anchor "
                      "did not post again"
                      % (anchor_id, getattr(other, "author_id", None), author))
            with store.unit(conn):
                _settle(store, anchor_id, at, "failed", detail)
            raise ifc.InterfaceRefused("anchor", "post",
                                       ifc.ARGUMENT_MISSING, detail)
    with store.unit(conn):                                  # short: the result
        if back is not None and back[1][1] == int(seq) and back[1][2] == head:
            _confirm(store, anchor_id, back[0].comment_id, at,
                     acceptance=acceptance_id)
            return AnchorPost("confirmed", anchor_id, seq, head, "",
                              back[0].comment_id)
        if back is not None:
            return _withhold(
                store, seq, head, at,
                [("mismatch", anchor_id, back[1][1], back[1][2])], poster,
                tracker=(back[0], back[1]), local=(seq, head))
        # not visible yet: the row stays `posted`, and the next tick looks again
        # before it settles it (S1)
        return AnchorPost("posted", anchor_id, seq, head,
                          "the comment is not visible after the write yet", None)


def _foreign_key_holder(rows, comments, author, ours):
    """(row, comment) when our own row's key is held by another author.

    Only rows that **our own account has not confirmed** are looked at: a
    stranger who copies the key of an anchor we already confirmed cannot stop
    the anchor, and a key nobody of ours ever wrote stays a report. A row of
    ours that our account has not confirmed, with its key in a stranger's hands,
    is the case S2 refuses on.
    """
    # only ids our own account has **no** comment for: when our comment is
    # there too, the row is ours to confirm and a copy of its key is a report,
    # not a block (round 5)
    mine = {parsed[0] for _comment, parsed in ours}
    by_id = {row["id"]: row for row in rows
             if row["state"] != "confirmed" and row["id"] not in mine}
    if not by_id:
        return None
    for comment in comments:
        key = getattr(comment, "key", None)
        if not isinstance(key, str) or not key.startswith(ANCHOR_KEY_PREFIX):
            continue
        if _same_author(getattr(comment, "author_id", None), author):
            continue
        row = by_id.get(key[len(ledger.KEY_PREFIX):])
        if row is not None:
            return row, comment
    return None


def _same_id_other_author(comments, anchor_id, author):
    """A comment carrying our anchor id that our account did not write, or None."""
    wanted = ledger.KEY_PREFIX + anchor_id
    for comment in comments:
        if getattr(comment, "key", None) == wanted and not _same_author(
                getattr(comment, "author_id", None), author):
            return comment
    return None


def _unknown(anchor_id, seq, head, exc):
    """The write's fate is unknown: the row stays `posted` for the next tick."""
    return AnchorPost("posted", anchor_id, seq, head,
                      "the write is unknown and the next tick settles it: %s"
                      % (exc,), None)


def _settle_rows(store, rows, ours, at):
    """A `posted` row is settled by lookup: confirmed, or not posted."""
    for row in rows:
        if row["state"] not in ("posted", "failed"):
            continue
        found = _find(ours, row["id"])
        if found is None:
            if row["state"] == "posted":
                _settle(store, row["id"], at, "failed",
                        "no comment for this attempt at the next tick: not "
                        "posted")
            continue
        if found[1][1] == int(row["events_seq"]) \
                and found[1][2] == row["chain_head"]:
            _confirm(store, row["id"], found[0].comment_id, at,
                     "reconciled by key")


def _find(ours, anchor_id):
    for comment, parsed in ours:
        if parsed[0] == anchor_id:
            return comment, parsed
    return None


def last_confirmed(conn):
    """The newest confirmed anchor row, or None (the `status` renderer's read)."""
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()
