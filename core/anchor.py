#!/usr/bin/env python3
"""anchor — the daily chain-head post, and the read-back that gates it (LED-1 R22).

The anchor is the one part of the chain that lives outside this machine, so it is
the part a rewritten prefix cannot reach. R22 says what that costs: **before each
post** the governor reads the last posted head back from the tracker and
recomputes the chain up to it; a mismatch pages and nothing is posted.

That read-back is the rule this module is built on, and the round-2 review found
three ways to get it wrong:

  * **the truth is the tracker's, not the local row's.** The last posted head is
    the newest anchor comment on the issue, read from the tracker. The local
    `anchors` table is a cache to be reconciled against it: no local row while
    the tracker holds one, a local row the tracker does not hold, or a local row
    older than the tracker's are each a reason to **withhold and page** — the
    store may have lost or been given a row, and posting would bless it.
  * **only our own account's comments count.** A comment that carries our key
    but another author's id is reported (a page naming the author) and never
    trusted; it cannot make a post proceed and it cannot make one fail silently.
  * **a store that cannot vouch for itself is withheld, not raised.** A row that
    was changed without re-chaining, and a log emptied under an existing anchor,
    are both `withheld` with a page, so the governor's tick keeps running and
    you are told.

The post itself is LED-4's shape without P03's tables: an `anchors` row in state
`posted` written **before** the tracker call, the comment carrying
`bvh:<anchor id>` on its last line (4.3a item 7), the read-back by that key, and
the row moved to `confirmed`. A reply lost after the write leaves the row
`posted`; the next tick finds the comment by its key and confirms it instead of
posting a second one. An outage that wrote nothing is **settled by the same
lookup** — the row is marked `failed`, so it does not block every later post —
and a lookup that itself fails leaves the row `posted`, which is the honest
"unknown". The post refuses to run inside a caller's transaction: a tracker call
inside it would hold the write lock for the length of a network call.

Stdlib only, Python 3.10.
"""
import os
import re
import sys
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

ANCHOR_ENTITY = "anchor"
ANCHOR_PREFIX = "anchor-"
_BODY = re.compile(r"^anchor (?P<id>[A-Za-z0-9._:-]+)\nseq (?P<seq>\d+)\n"
                   r"head (?P<head>[0-9a-f]{64})\nbvh:(?P<key>[A-Za-z0-9._:-]+)$")


class AnchorPost(NamedTuple):
    """What one post attempt did, and what the rows say about it."""

    state: str                  # empty | posted | confirmed | withheld | failed
    anchor_id: str
    seq: int
    head: str
    detail: str
    posted_readback: Optional[str]


def body_for(anchor_id, seq, head):
    """The comment body: the head, and the key on the last line (4.3a item 7)."""
    return ("anchor %s\nseq %d\nhead %s\n%s%s"
            % (anchor_id, int(seq), head, ledger.KEY_PREFIX, anchor_id))


def parse_body(body):
    """(anchor id, seq, head) from a body, or None when it is not exactly ours."""
    if not isinstance(body, str):
        return None
    match = _BODY.match(body.strip())
    if match is None:
        return None
    if match.group("key") != match.group("id"):
        return None
    return match.group("id"), int(match.group("seq")), match.group("head")


def _anchors_from(comments, author, issue_key, key_prefix=ledger.KEY_PREFIX):
    """(ours, foreign): the anchor comments by our account, and the others."""
    ours = []
    foreign = []
    for comment in comments:
        key = getattr(comment, "key", None)
        if not isinstance(key, str) or not key.startswith(key_prefix):
            continue
        parsed = parse_body(comment.body)
        if parsed is None:
            continue
        if getattr(comment, "author_id", None) == author:
            ours.append((parsed, comment))
        else:
            foreign.append((parsed, comment))
    return ours, foreign


def _next_id(conn, seq):
    taken = conn.execute("SELECT COUNT(*) FROM anchors").fetchone()[0]
    return "%s%d-%d" % (ANCHOR_PREFIX, int(seq), int(taken) + 1)


def _record(conn, anchor_id, seq, head, at, poster, state, note=None):
    conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, poster, "
                 "state, note) VALUES(?, ?, ?, ?, ?, ?, ?)",
                 (anchor_id, at or "", int(seq), head, poster, state, note))


def _withhold(store, seq, head, at, reason, poster):
    conn = store.connection()
    with ledger._Unit(conn):
        anchor_id = _next_id(conn, seq)
        _record(conn, anchor_id, seq, head, at, poster, "withheld", reason)
        store.append(conn, ifc.Event(
            event_id="page:%s:create:1" % anchor_id, kind="page",
            entity_type=ANCHOR_ENTITY, entity_id=anchor_id,
            at=ledger._clock(at),
            payload={"reason": reason, "seq": int(seq), "head": head}), 0)
    return AnchorPost("withheld", anchor_id, seq, head, reason, None)


def _report(store, at, reason, payload):
    conn = store.connection()
    with ledger._Unit(conn):
        key = "note-%s" % (abs(hash(reason)) % (10 ** 12))
        store.append(conn, ifc.Event(
            event_id="page:%s:create:1" % key, kind="page",
            entity_type=ANCHOR_ENTITY, entity_id=key, at=ledger._clock(at),
            payload=dict(payload, reason=reason)), 0)


def _local_rows(conn):
    return conn.execute(
        "SELECT * FROM anchors WHERE state IN ('posted', 'confirmed') "
        "ORDER BY rowid").fetchall()


def _settle_failed(store, anchor_id, at, reason):
    conn = store.connection()
    with ledger._Unit(conn):
        conn.execute("UPDATE anchors SET state='failed', note=? WHERE id=?",
                     (reason, anchor_id))


def _confirm(store, anchor_id, readback, at, note):
    conn = store.connection()
    row = conn.execute("SELECT events_seq, chain_head FROM anchors WHERE id=?",
                       (anchor_id,)).fetchone()
    with ledger._Unit(conn):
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


def post(store, adapter, issue_key, at=None, poster="governor", author=None):
    """Read the last posted head back from the tracker, then post if it agrees."""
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
            "the post runs its own units; a caller's transaction would hold the "
            "write lock across the tracker call")
    seq, head = store.chain_head(conn)
    rows = _local_rows(conn)
    if seq == 0:
        if rows:
            return _withhold(store, 0, ledger.EMPTY_HEAD, at,
                             "the log is empty and %d anchor row(s) remain: the "
                             "store cannot vouch for what was posted"
                             % len(rows), poster)
        return AnchorPost("empty", "", 0, ledger.EMPTY_HEAD,
                          "nothing to anchor: the log is empty", None)
    comments = adapter.read_comments(issue_key)
    ours, foreign = _anchors_from(comments, author, issue_key)
    if foreign:
        _report(store, at, "a comment carries our anchor key but another "
                           "author wrote it; it is reported and not trusted",
                {"authors": sorted({str(comment.author_id)
                                    for _parsed, comment in foreign}),
                 "keys": sorted({str(comment.key)
                                 for _parsed, comment in foreign})})
    if ours:
        (tracker_id, tracker_seq, tracker_head), newest = ours[-1]
    else:
        tracker_id = tracker_seq = tracker_head = None
    if not rows:
        if ours:
            return _withhold(
                store, seq, head, at,
                "the tracker holds an anchor (%s at seq %d, head %s) the store "
                "has no row for" % (tracker_id, tracker_seq,
                                    str(tracker_head)[:12]), poster)
    else:
        local = rows[-1]
        if tracker_id is None:
            return _withhold(
                store, seq, head, at,
                "the store's newest anchor %s (seq %d) is not in the tracker as "
                "a comment by %r" % (local["id"], local["events_seq"], author),
                poster)
        if int(tracker_seq) > int(local["events_seq"]):
            return _withhold(
                store, seq, head, at,
                "the tracker is ahead of the store: its newest anchor is seq %d "
                "(%s), the store's is seq %d (%s)"
                % (tracker_seq, tracker_id, local["events_seq"], local["id"]),
                poster)
        if int(tracker_seq) < int(local["events_seq"]) \
                or tracker_id != local["id"]:
            return _withhold(
                store, seq, head, at,
                "the store's newest anchor %s (seq %d) is not the tracker's "
                "newest (%s at seq %d)"
                % (local["id"], local["events_seq"], tracker_id, tracker_seq),
                poster)
        try:
            recomputed = store.recompute_chain(conn, tracker_seq)
        except ifc.InterfaceRefused as exc:
            return _withhold(
                store, seq, head, at,
                "the store does not recompute to its own anchor at seq %d: %s"
                % (tracker_seq, exc.detail), poster)
        if recomputed != tracker_head or local["chain_head"] != tracker_head:
            return _withhold(
                store, seq, head, at,
                "the tracker holds head %s at seq %d; the rows recompute to %s "
                "and the row names %s"
                % (tracker_head, tracker_seq, recomputed,
                   local["chain_head"]), poster)
        if local["state"] == "posted":
            # the write landed and only the reply was lost: settle it
            _confirm(store, local["id"], newest.comment_id, at,
                     "reconciled by key")
            return AnchorPost("confirmed", local["id"], local["events_seq"],
                              local["chain_head"],
                              "reconciled by key: the write landed and the reply "
                              "was lost", newest.comment_id)
    anchor_id = _next_id(conn, seq)
    with ledger._Unit(conn):
        _record(conn, anchor_id, seq, head, at, poster, "posted")
    key = ledger.KEY_PREFIX + anchor_id
    try:
        delivery = adapter.comment(issue_key, body_for(anchor_id, seq, head),
                                   key)
    except ifc.InterfaceRefused as exc:
        return _settle(store, adapter, issue_key, anchor_id, seq, head, at,
                       author, exc)
    return _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq,
                                  head, at, author, delivery)


def _settle(store, adapter, issue_key, anchor_id, seq, head, at, author, exc):
    """An adapter refusal: look the key up, and never leave a blocking row."""
    try:
        comments = adapter.read_comments(issue_key)
    except ifc.InterfaceRefused:
        return AnchorPost("posted", anchor_id, seq, head,
                          "the write is unknown and the tracker cannot be read: "
                          "%s" % (exc,), None)
    ours, _foreign = _anchors_from(comments, author, issue_key)
    for (found_id, found_seq, found_head), comment in ours:
        if found_id == anchor_id and found_seq == int(seq) \
                and found_head == head:
            _confirm(store, anchor_id, comment.comment_id, at,
                     "reconciled by key after a refusal")
            return AnchorPost("confirmed", anchor_id, seq, head,
                              "the write landed and the call refused", 
                              comment.comment_id)
    _settle_failed(store, anchor_id, at,
                   "the tracker refused and holds no such comment: settled")
    return AnchorPost("failed", anchor_id, seq, head,
                      "the tracker holds no comment for this attempt, so it is "
                      "settled as not written: %s" % (exc,), None)


def _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq, head, at,
                           author, delivery):
    comments = adapter.read_comments(issue_key)
    ours, _foreign = _anchors_from(comments, author, issue_key)
    for (found_id, found_seq, found_head), comment in ours:
        if found_id == anchor_id:
            if found_seq != int(seq) or found_head != head:
                return _withhold(
                    store, seq, head, at,
                    "the comment came back with another head: %s at seq %d"
                    % (found_head, found_seq), "governor")
            _confirm(store, anchor_id, comment.comment_id, at, None)
            return AnchorPost("confirmed", anchor_id, seq, head, "",
                              comment.comment_id)
    return AnchorPost("posted", anchor_id, seq, head,
                      "the comment is not readable yet as ours",
                      getattr(delivery, "remote_id", None))


def last_confirmed(conn):
    """The newest confirmed anchor row, or None (the `status` renderer's read)."""
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()
