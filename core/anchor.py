#!/usr/bin/env python3
"""anchor — the daily chain-head post, and the read-back that gates it (LED-1 R22).

The anchor is the one part of the chain that lives outside this machine, so it is
the part a rewritten prefix cannot reach. R22 says what that costs:

  * **before each post** the governor reads the last posted head back from the
    tracker and recomputes the chain up to it (without that, today's post would
    bless a rewritten prefix);
  * a mismatch **pages and nothing is posted**;
  * `status` prints the age of the last confirmed anchor (the renderer is S9's,
    which reads the `anchors` rows this module writes).

So the post is three rows and one call: an `anchors` row in state `posted`
written **before** the tracker call (the intent, LED-4's shape), the comment
carrying `bvh:<anchor id>` on its last line (4.3a item 7), the read-back by that
key, and the row moved to `confirmed`. A reply lost after the write leaves the
row `posted`; the next tick finds the comment by its key and confirms it instead
of posting a second one. `anchors` rows are guarded: a confirmed or withheld row
cannot be updated or deleted, so the record of what was posted stays.

The comparison uses the *rows*, not the store's own summary: `recompute_chain`
walks every event up to the anchored seq and rehashes it, so a store that was
rewritten consistently still fails against the head the tracker holds.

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
HEAD_LINE = re.compile(r"^head ([0-9a-f]{64})$", re.M)
SEQ_LINE = re.compile(r"^seq (\d+)$", re.M)


class AnchorPost(NamedTuple):
    """What one post attempt did, and what the rows say about it."""

    state: str                  # empty | posted | confirmed | withheld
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
    """(seq, head) from a comment body, or None when it carries neither."""
    if not isinstance(body, str):
        return None
    seq = SEQ_LINE.search(body)
    head = HEAD_LINE.search(body)
    if seq is None or head is None:
        return None
    return int(seq.group(1)), head.group(1)


def _read_back(adapter, issue_key, key):
    """The comment carrying this key, by the field the API returns verbatim."""
    for comment in reversed(adapter.read_comments(issue_key)):
        if getattr(comment, "key", None) == key:
            return comment
    return None


def _next_id(conn, seq):
    taken = conn.execute("SELECT COUNT(*) FROM anchors").fetchone()[0]
    return "anchor-%d-%d" % (int(seq), int(taken) + 1)


def _record(conn, anchor_id, seq, head, at, poster, state, note=None):
    conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, poster, "
                 "state, note) VALUES(?, ?, ?, ?, ?, ?, ?)",
                 (anchor_id, at or "", int(seq), head, poster, state, note))


def _withhold(store, conn, seq, head, at, reason, poster):
    anchor_id = _next_id(conn, seq)
    _record(conn, anchor_id, seq, head, at, poster, "withheld", reason)
    store.append(conn, ifc.Event(
        event_id="page-" + anchor_id, kind="page", entity_type=ANCHOR_ENTITY,
        entity_id=anchor_id, at=at or "",
        payload={"reason": reason, "seq": int(seq), "head": head}), 0)
    return AnchorPost("withheld", anchor_id, seq, head, reason, None)


def post(store, adapter, issue_key, at=None, poster="governor"):
    """Read the last posted head back, then post the current head if it agrees."""
    if not issue_key:
        raise ifc.InterfaceRefused("anchor", "post", ifc.ARGUMENT_MISSING,
                                   "an anchor names its tracker issue")
    conn = store.connection()
    seq, head = store.chain_head(conn)
    if seq == 0:
        return AnchorPost("empty", "", 0, ledger.EMPTY_HEAD,
                          "nothing to anchor: the log is empty", None)
    previous = conn.execute(
        "SELECT * FROM anchors WHERE state IN ('posted', 'confirmed') "
        "ORDER BY rowid DESC LIMIT 1").fetchone()
    if previous is not None:
        key = ledger.KEY_PREFIX + previous["id"]
        found = _read_back(adapter, issue_key, key)
        if found is None:
            return _withhold(
                store, conn, seq, head, at,
                "the posted head %s (seq %d) is not in the tracker: nothing "
                "is posted until it is found or explained"
                % (previous["chain_head"], previous["events_seq"]), poster)
        recomputed = store.recompute_chain(conn, previous["events_seq"])
        carried = parse_body(found.body)
        if previous["state"] == "posted" and carried is not None \
                and recomputed == previous["chain_head"] \
                and carried[1] == recomputed:
            # the write landed and only the reply was lost: settle it, and do
            # not post a second anchor for the same head
            conn.execute("UPDATE anchors SET state='confirmed', posted_readback=?, "
                         "confirmed_at=?, note=? WHERE id=?",
                         (found.comment_id, at or "", "reconciled by key",
                          previous["id"]))
            store.append(conn, ifc.Event(
                event_id="anchor-confirmed-" + previous["id"], kind="anchor",
                entity_type=ANCHOR_ENTITY, entity_id=previous["id"],
                at=at or "",
                payload={"seq": previous["events_seq"],
                         "head": previous["chain_head"],
                         "readback": found.comment_id,
                         "reconciled": True}), 0)
            return AnchorPost("confirmed", previous["id"],
                              previous["events_seq"], previous["chain_head"],
                              "reconciled by key: the write landed and the reply "
                              "was lost", found.comment_id)
        if recomputed != previous["chain_head"]:
            return _withhold(
                store, conn, seq, head, at,
                "the rows do not recompute to the posted head at seq %d: the row "
                "says %s, recomputation gives %s"
                % (previous["events_seq"], previous["chain_head"], recomputed),
                poster)
        if carried is None:
            return _withhold(
                store, conn, seq, head, at,
                "the tracker's comment %s carries no head"
                % found.comment_id, poster)
        if carried[0] != previous["events_seq"] or carried[1] != recomputed:
            return _withhold(
                store, conn, seq, head, at,
                "the tracker holds head %s at seq %d; the rows recompute to %s "
                "at seq %d" % (carried[1], carried[0], recomputed,
                               previous["events_seq"]), poster)
    anchor_id = _next_id(conn, seq)
    _record(conn, anchor_id, seq, head, at, poster, "posted")
    key = ledger.KEY_PREFIX + anchor_id
    try:
        delivery = adapter.comment(issue_key, body_for(anchor_id, seq, head), key)
    except ifc.InterfaceRefused as exc:
        return AnchorPost("posted", anchor_id, seq, head,
                          "the reply was lost after the write: %s" % (exc,), None)
    found = _read_back(adapter, issue_key, key)
    if found is None:
        return AnchorPost("posted", anchor_id, seq, head,
                          "the comment is not in the tracker yet",
                          getattr(delivery, "remote_id", None))
    conn.execute("UPDATE anchors SET state='confirmed', posted_readback=?, "
                 "confirmed_at=? WHERE id=?",
                 (found.comment_id, at or "", anchor_id))
    store.append(conn, ifc.Event(
        event_id="anchor-" + anchor_id, kind="anchor",
        entity_type=ANCHOR_ENTITY, entity_id=anchor_id, at=at or "",
        payload={"seq": int(seq), "head": head,
                 "readback": found.comment_id}), 0)
    return AnchorPost("confirmed", anchor_id, seq, head, "",
                      found.comment_id)


def last_confirmed(conn):
    """The newest confirmed anchor row, or None (the `status` renderer's read)."""
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()
