#!/usr/bin/env python3
"""anchor — the chain head posted outside this machine, and the read-back that gates it.

The anchor is the one part of the chain that lives outside this machine, so it is
the part a rewritten prefix cannot reach. There is **no newest comment**: a
comment's time and id are not evidence of anything. On every post the governor
reads *all* anchor comments of the configured own account, recomputes the local
chain once, and requires every comment to agree with it at the sequence number
the comment states. This makes a late comment, two comments written in the same
second and the order the adapter returns them harmless.

Rules, each with a case that fails when it is removed:

  * **the tracker is the truth and the store must agree with it.** A comment
    that does not recompute to the head it states, a comment the store has no
    row for, a confirmed row whose stored head is not the chain's, a confirmed
    row whose comment is gone from the tracker, and a store whose rows no longer
    recompute are each a *deviation*: the post is withheld and pages. Nothing is
    posted over a deviation.
  * **a deviation is set aside only by an explicit, recorded act.**
    `accept_restored()` names who and why and stores **exactly** the deviations
    seen at that moment. The next post ignores only that list; an edited
    comment, a new comment or a new missing row withholds again. The comment
    that follows names the acceptance: who, why, how many were set aside, and
    the heads.
  * **a write that did not land is retried, not mourned.** A refusal from the
    tracker is settled at once by looking the key up: the comment is there and
    agrees (id, seq *and* head) and the row is confirmed, or it is not and the
    row becomes `failed`, so the next tick posts the head again. Only a read
    that itself fails leaves the row `posted`, and the next tick settles it.
  * **a foreign comment is reported once, and does not stop the anchor.** A
    comment carrying our key by another account is a page naming the author; its
    event id carries the comment's id, so a second tick reports nothing new.
  * **an empty store reads the tracker before it says "empty".**
  * **two ticks at once: one posts, the other refuses `lock_held`.** The whole
    tick is one `BEGIN IMMEDIATE` (no second lock mechanism, no queue: the busy
    wait is zero for that begin), so the row, the comment and the confirmation
    are one unit and a second tick is told to retry rather than racing.

The post is LED-4's shape without P03's tables: an `anchors` row in state
`posted` written **before** the tracker call, the comment carrying `bvh:<anchor
id>` on its last line, the read-back by that key, and the row moved to
`confirmed` with an `anchor` event. Anchor ids carry a uuid part, so an id is
never reused — not across a restore, not ever.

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
import ledger  # noqa: E402

ANCHOR_ENTITY = "anchor"
ACCEPTANCE_ENTITY = "anchor_acceptance"
ANCHOR_PREFIX = "anchor-"
#: Four required lines, an optional acceptance line, and our key last. A body
#: that states its head twice, or in any other order, is not ours.
_BODY = re.compile(
    r"^anchor (?P<id>[A-Za-z0-9._:-]+)\n"
    r"seq (?P<seq>\d+)\n"
    r"head (?P<head>[0-9a-f]{64})\n"
    r"(?:acceptance (?P<acceptance>[^\n]+)\n)?"
    r"bvh:(?P<key>[A-Za-z0-9._:-]+)$")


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
    return wrapper


# ---------------------------------------------------------------------------
# Reading the tracker and the store
# ---------------------------------------------------------------------------

def _anchors_from(comments, author):
    """(ours, foreign, unparsable) -- by author, never by list order."""
    ours = []
    foreign = []
    unparsable = []
    for comment in comments:
        key = getattr(comment, "key", None)
        if not isinstance(key, str) or not key.startswith(ledger.KEY_PREFIX):
            continue
        parsed = parse_body(comment.body)
        if parsed is None:
            unparsable.append(comment)
        elif getattr(comment, "author_id", None) == author:
            ours.append((comment, parsed))
        else:
            foreign.append((comment, parsed))
    return ours, foreign, unparsable


def _chain(conn):
    """Every seq's head, recomputed once from the rows; None when one is off."""
    heads = {}
    previous = ledger.EMPTY_HEAD
    try:
        rows = conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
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

    Each entry is `(kind, key, seq, head)`: `mismatch` and `missing_row` for a
    comment, `unparsable` for a body that is not ours, `row_head` for a stored
    head that is not the chain's, `missing_confirmed` for a confirmed row whose
    comment is gone. `broken_chain` is the one entry no acceptance can set
    aside: the store's own log does not recompute.
    """
    if chain is None:
        return [("broken_chain", "", 0, "")]
    found = set()
    by_id = {}
    for row in rows:
        by_id[row["id"]] = row
    for comment in unparsable:
        found.add(("unparsable", str(comment.comment_id), 0, ""))
    stated = set()
    for _comment, parsed in ours:
        anchor_id, seq, head = parsed[0], parsed[1], parsed[2]
        stated.add(anchor_id)
        if chain.get(seq) != head:
            found.add(("mismatch", anchor_id, seq, head))
        elif anchor_id not in by_id:
            found.add(("missing_row", anchor_id, seq, head))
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
            if parsed[0] != row["id"]:
                continue
            if parsed[1] != int(row["events_seq"]) \
                    or parsed[2] != row["chain_head"]:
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
                         "the rows recompute to %s there (a restored or rewritten "
                         "history)" % (key, head, seq, "another head"))
        elif kind == "missing_row":
            parts.append("the tracker holds anchor %s at seq %d (head %s) that no "
                         "local anchor row records; the store cannot vouch for "
                         "it" % (key, seq, head))
        elif kind == "unparsable":
            parts.append("the tracker comment %s carries our key but not our "
                         "four lines" % key)
        elif kind == "row_head":
            parts.append("the local anchor row %s names head %s at seq %d; the "
                         "rows recompute to another head there" % (key, head, seq))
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
# Writing (always inside the tick's unit)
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


def _report_foreign(store, foreign, at):
    """Page once per foreign comment; a repeat reports nothing and posts on."""
    conn = store.connection()
    for comment, parsed in foreign:
        event_id = "page:foreign:%s:1" % comment.comment_id
        if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)
                        ).fetchone() is not None:
            continue
        store.append(conn, ifc.Event(
            event_id=event_id, kind="page", entity_type=ANCHOR_ENTITY,
            entity_id=str(comment.comment_id), at=ledger._clock(at),
            payload={"reason": "a comment carries our anchor key but another "
                               "author wrote it; reported, not trusted",
                     "author": str(comment.author_id),
                     "key": str(comment.key),
                     "anchor_id": parsed[0]}), 0)


def _settle(store, anchor_id, at, state, note):
    store.connection().execute(
        "UPDATE anchors SET state=?, note=? WHERE id=?",
        (state, note, anchor_id))


def _confirm(store, anchor_id, readback, at, note=None):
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
                 "readback": readback}), current)


def _accepted(conn):
    """The latest recorded act, if it names the deviations seen now."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND kind='decision' "
        "ORDER BY seq DESC LIMIT 1", (ACCEPTANCE_ENTITY,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return None
    recorded = tuple(tuple(item) for item in (payload.get("deviations") or ()))
    if not recorded:
        return None
    return dict(payload, recorded=recorded)


# ---------------------------------------------------------------------------
# accept_restored: the explicit act that sets a restored history aside
# ---------------------------------------------------------------------------

@_guarded
def accept_restored(store, withheld, actor, reason, at=None):
    """Record the act that sets aside **exactly** the deviations seen now.

    `withheld` is the `AnchorPost` the post returned, carrying its deviation
    list: the comment ids with their seq and head, and the confirmed rows the
    tracker has lost. The act needs no local head — it works for a backup older
    than the first anchor and for a deleted comment alike — and it is never
    automatic: the next post ignores only this list, and withholds again as soon
    as a comment is edited or a new deviation appears.
    """
    if not isinstance(withheld, AnchorPost) or withheld.state != "withheld":
        raise ifc.InterfaceRefused("anchor", "accept_restored",
                                   ifc.ARGUMENT_MISSING,
                                   "an acceptance names a withheld post")
    deviations = tuple(tuple(item) for item in (withheld.deviations or ()))
    if not deviations:
        raise ifc.InterfaceRefused(
            "anchor", "accept_restored", ifc.ARGUMENT_MISSING,
            "this withholding saw no deviation to set aside; a store whose own "
            "log does not recompute is not a restored history")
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
            payload={"actor": actor, "reason": reason,
                     "withheld_id": withheld.anchor_id,
                     "deviations": [list(item) for item in deviations],
                     "count": len(deviations),
                     "tracker_id": withheld.tracker_id,
                     "tracker_seq": withheld.tracker_seq,
                     "tracker_head": withheld.tracker_head,
                     "local_seq": seq, "local_head": head}), 0)
    return acceptance_id


# ---------------------------------------------------------------------------
# post
# ---------------------------------------------------------------------------

@_guarded
def post(store, adapter, issue_key, at=None, poster="governor", author=None):
    """Read every anchor comment back, then post the head if it moved on."""
    if not issue_key or not isinstance(issue_key, str):
        raise ifc.InterfaceRefused("anchor", "post", ifc.ARGUMENT_MISSING,
                                   "an anchor names its tracker issue")
    if not author or not isinstance(author, str):
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.ARGUMENT_MISSING,
            "the anchor must know the account its comments are written as; "
            "without it a comment by another author would be trusted")
    conn = store.connection()
    if conn.in_transaction:
        raise ifc.InterfaceRefused(
            "anchor", "post", ifc.LOCK_HELD,
            "the post runs its own transaction; a caller's transaction would "
            "hold the write lock across the tracker call")
    # the whole tick is one BEGIN IMMEDIATE, and it does not queue: a second
    # tick is told `lock_held` instead of racing this one.
    try:
        wait = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    except sqlite3.Error as exc:
        raise ifc.InterfaceRefused("anchor", "post", ifc.LOCK_HELD,
                                   "the store cannot be configured: %s" % (exc,))
    try:
        conn.execute("PRAGMA busy_timeout=0")
        with store.unit(conn):
            return _tick(store, adapter, issue_key, at, poster, author)
    finally:
        try:
            conn.execute("PRAGMA busy_timeout=%d" % wait)
        except sqlite3.Error:
            pass


def _tick(store, adapter, issue_key, at, poster, author):
    conn = store.connection()
    seq, head = store.chain_head(conn)
    rows = conn.execute("SELECT * FROM anchors ORDER BY rowid").fetchall()
    comments = adapter.read_comments(issue_key)      # a refusal here propagates
    ours, foreign, unparsable = _anchors_from(comments, author)
    _report_foreign(store, foreign, at)

    chain = _chain(conn)
    deviations = _deviations(rows, ours, unparsable, chain)
    accepted = _accepted(conn)
    if deviations and (accepted is None
                       or accepted["recorded"] != tuple(deviations)):
        return _withhold(store, seq, head, at, deviations, poster,
                         tracker=_highest(ours), local=(seq, head))

    # every comment agrees, or an act set exactly these deviations aside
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

    if seq == 0 and not ours and not rows:
        return AnchorPost("empty", "", 0, ledger.EMPTY_HEAD,
                          "nothing to anchor: the log is empty and the tracker "
                          "holds no anchor", None)

    acceptance = None
    if accepted is not None:
        acceptance = "%s: %s; %d set aside; old %s -> new %s" % (
            _line(accepted.get("actor")), _line(accepted.get("reason")),
            int(accepted.get("count") or len(accepted["recorded"])),
            str(accepted.get("tracker_head") or ledger.EMPTY_HEAD)[:12],
            str(head)[:12])
    anchor_id = _next_id(conn, seq)
    _record(conn, anchor_id, seq, head, at, poster, "posted")
    key = ledger.KEY_PREFIX + anchor_id
    try:
        delivery = adapter.comment(
            issue_key, body_for(anchor_id, seq, head, acceptance), key)
    except ifc.InterfaceRefused as exc:
        return _settle_after_refusal(store, adapter, issue_key, anchor_id, seq,
                                     head, at, author, exc, poster)
    return _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq,
                                  head, at, author, delivery, poster)


def _find(ours, anchor_id):
    for comment, parsed in ours:
        if parsed[0] == anchor_id:
            return comment, parsed
    return None


def _settle_after_refusal(store, adapter, issue_key, anchor_id, seq, head, at,
                          author, exc, poster="governor"):
    """An adapter refusal: look the key up, and never leave a blocking row."""
    try:
        comments = adapter.read_comments(issue_key)
    except ifc.InterfaceRefused:
        return AnchorPost("posted", anchor_id, seq, head,
                          "the write is unknown and the tracker cannot be read: "
                          "%s" % (exc,), None)
    ours, _foreign, _bad = _anchors_from(comments, author)
    found = _find(ours, anchor_id)
    if found is not None:
        # id, seq *and* head: an id that came back with another head is not a
        # confirmation, it is the worst kind of false "confirmed"
        if found[1][1] == int(seq) and found[1][2] == head:
            _confirm(store, anchor_id, found[0].comment_id, at,
                     "reconciled by key after a refusal")
            return AnchorPost("confirmed", anchor_id, seq, head,
                              "the write landed and the call refused",
                              found[0].comment_id)
        _settle(store, anchor_id, at, "failed",
                "the comment for this id states another head; not confirmed")
        return _withhold(
            store, seq, head, at,
            [("mismatch", anchor_id, found[1][1], found[1][2])], poster,
            tracker=(found[0], found[1]), local=(seq, head))
    _settle(store, anchor_id, at, "failed",
            "the tracker refused and holds no such comment: not posted")
    return AnchorPost("failed", anchor_id, seq, head,
                      "the tracker holds no comment for this attempt, so it is "
                      "not posted: %s" % (exc,), None)


def _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq, head, at,
                           author, delivery, poster="governor"):
    comments = adapter.read_comments(issue_key)
    ours, _foreign, _bad = _anchors_from(comments, author)
    found = _find(ours, anchor_id)
    if found is not None:
        if found[1][1] != int(seq) or found[1][2] != head:
            return _withhold(
                store, seq, head, at,
                [("mismatch", anchor_id, found[1][1], found[1][2])], poster,
                tracker=(found[0], found[1]), local=(seq, head))
        _confirm(store, anchor_id, found[0].comment_id, at)
        return AnchorPost("confirmed", anchor_id, seq, head, "",
                          found[0].comment_id)
    return AnchorPost("posted", anchor_id, seq, head,
                      "the comment is not readable yet as ours",
                      getattr(delivery, "remote_id", None))


def last_confirmed(conn):
    """The newest confirmed anchor row, or None (the `status` renderer's read)."""
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()
