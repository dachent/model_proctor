#!/usr/bin/env python3
"""anchor — the daily chain-head post, and the read-back that gates it (LED-1 R22).

The anchor is the one part of the chain that lives outside this machine, so it is
the part a rewritten prefix cannot reach. R22: **before each post** the governor
reads the last posted head back from the tracker and recomputes the chain up to
it; a mismatch pages and nothing is posted.

Round 3 found that rule could stop the anchor for good, and this module settles
it:

  * **the tracker is the truth, and the store must agree with it.** The last
    posted head is the newest anchor comment by the configured own account,
    chosen by its time and id (never by the order the adapter returned). A local
    row the tracker does not hold, a row that is older than the tracker's, and a
    store that does not recompute are each `withheld` with a page.
  * **a write that did not land is retried, not mourned.** A row left `posted`
    by a kill between the row and the comment, or by an outage that wrote
    nothing, is settled at the next tick by the key's lookup: no comment means
    the row becomes `failed` (nothing was posted) and the current head is posted
    again. Only a read that itself fails leaves the post unknown.
  * **a restored history needs an explicit act.** After a restore from an older
    backup the tracker is ahead of the store, and that is withheld — never
    accepted on its own. `accept_restored()` records the owner's act (who, the
    reason, and both heads) as a ledger event; the next post proceeds only while
    both heads still match that record, and withholds again once either moves.
  * **a foreign comment is reported once, and does not stop the anchor.** Each
    comment that carries our key but another author is a page naming the author;
    its event id is the comment's, so a second tick reports nothing new and the
    post goes ahead against the account's own comments.
  * **an empty store reads the tracker before it says "empty".** A new or
    emptied store that is asked to anchor an empty log with anchors on the
    tracker is withheld, not reported as "nothing to anchor".

The post is LED-4's shape without P03's tables: an `anchors` row in state
`posted` written **before** the tracker call, the comment carrying
`bvh:<anchor id>` on its last line, the read-back by that key, and the row moved
to `confirmed` with an `anchor` event whose id carries its revision. It refuses
to run inside a caller's transaction: a tracker call inside it would hold the
write lock for the length of a network call.

Stdlib only, Python 3.10.
"""
import hashlib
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
ACCEPTANCE_ENTITY = "anchor_acceptance"
ANCHOR_PREFIX = "anchor-"
_BODY = re.compile(r"^anchor (?P<id>[A-Za-z0-9._:-]+)\nseq (?P<seq>\d+)\n"
                   r"head (?P<head>[0-9a-f]{64})\nbvh:(?P<key>[A-Za-z0-9._:-]+)$")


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


def _ordered(comments):
    """By time and id, never by the order the adapter happens to return."""
    return sorted(comments, key=lambda item: (str(item[0].at or ""),
                                              str(item[0].comment_id)))


def _anchors_from(comments, author):
    """(ours, foreign): anchor comments by our account, and everyone else's."""
    ours = []
    foreign = []
    for comment in comments:
        key = getattr(comment, "key", None)
        if not isinstance(key, str) or not key.startswith(ledger.KEY_PREFIX):
            continue
        parsed = parse_body(comment.body)
        if parsed is None:
            continue
        (ours if getattr(comment, "author_id", None) == author
         else foreign).append((comment, parsed))
    return _ordered(ours), _ordered(foreign)


def _next_id(conn, seq):
    taken = conn.execute("SELECT COUNT(*) FROM anchors").fetchone()[0]
    return "%s%d-%d" % (ANCHOR_PREFIX, int(seq), int(taken) + 1)


def _record(conn, anchor_id, seq, head, at, poster, state, note=None):
    conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, poster, "
                 "state, note) VALUES(?, ?, ?, ?, ?, ?, ?)",
                 (anchor_id, at or "", int(seq), head, poster, state, note))


def _withhold(store, seq, head, at, reason, poster, tracker=None, local=None):
    conn = store.connection()
    with ledger._Unit(conn):
        anchor_id = _next_id(conn, seq)
        _record(conn, anchor_id, seq, head, at, poster, "withheld", reason)
        store.append(conn, ifc.Event(
            event_id="page:%s:withheld:1" % anchor_id, kind="page",
            entity_type=ANCHOR_ENTITY, entity_id=anchor_id,
            at=ledger._clock(at),
            payload={"reason": reason, "seq": int(seq), "head": head}), 0)
    return AnchorPost(
        "withheld", anchor_id, seq, head, reason, None,
        tracker_id=tracker[0] if tracker else None,
        tracker_seq=tracker[1] if tracker else None,
        tracker_head=tracker[2] if tracker else None,
        local_seq=local[0] if local else None,
        local_head=local[1] if local else None)


def _report_foreign(store, foreign, at):
    """Page once per foreign comment; a repeat reports nothing and posts on."""
    conn = store.connection()
    for comment, parsed in foreign:
        event_id = "page:foreign:%s:1" % comment.comment_id
        if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)
                        ).fetchone() is not None:
            continue
        with ledger._Unit(conn):
            store.append(conn, ifc.Event(
                event_id=event_id, kind="page", entity_type=ANCHOR_ENTITY,
                entity_id=comment.comment_id, at=ledger._clock(at),
                payload={"reason": "a comment carries our anchor key but "
                                   "another author wrote it; reported, not "
                                   "trusted",
                         "author": str(comment.author_id),
                         "key": str(comment.key),
                         "anchor_id": parsed[0]}), 0)


def _settle(store, anchor_id, at, state, note):
    conn = store.connection()
    with ledger._Unit(conn):
        conn.execute("UPDATE anchors SET state=?, note=? WHERE id=?",
                     (state, note, anchor_id))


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


def _accepted(conn, tracker, local):
    """The owner's recorded act, if it still matches both heads."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND kind='decision' "
        "ORDER BY seq DESC LIMIT 1", (ACCEPTANCE_ENTITY,)).fetchone()
    if row is None:
        return None
    import json
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return None
    if (payload.get("tracker_seq"), payload.get("tracker_head"),
            payload.get("local_seq"), payload.get("local_head")) != (
            tracker[1], tracker[2], local[0], local[1]):
        return None
    return payload


def accept_restored(store, withheld, actor, reason, at=None):
    """Record the owner's act that accepts a restored history — never automatic.

    `withheld` is the `AnchorPost` the post returned: it carries both heads. The
    act is a ledger event naming who, why, and the two heads; the next post
    proceeds only while the tracker and the store still hold exactly those
    heads.
    """
    if not isinstance(withheld, AnchorPost) or withheld.state != "withheld":
        raise ifc.InterfaceRefused("anchor", "accept_restored",
                                   ifc.ARGUMENT_MISSING,
                                   "an acceptance names a withheld post")
    for name, value in (("actor", actor), ("reason", reason)):
        if not isinstance(value, str) or not value.strip():
            raise ifc.InterfaceRefused("anchor", "accept_restored",
                                       ifc.ARGUMENT_MISSING,
                                       f"an acceptance carries its {name}")
    if withheld.tracker_seq is None or withheld.local_seq is None:
        raise ifc.InterfaceRefused("anchor", "accept_restored",
                                   ifc.ARGUMENT_MISSING,
                                   "the withholding compared no heads")
    conn = store.connection()
    with ledger._Unit(conn):
        acceptance_id = "acc-%s" % hashlib.sha256(
            ("%s|%s|%s" % (withheld.anchor_id, withheld.tracker_head,
                           withheld.local_head)).encode("utf-8")).hexdigest()[:16]
        store.append(conn, ifc.Event(
            event_id="acceptance:%s:1" % acceptance_id, kind="decision",
            entity_type=ACCEPTANCE_ENTITY, entity_id=acceptance_id,
            at=ledger._clock(at),
            payload={"actor": actor, "reason": reason,
                     "withheld_id": withheld.anchor_id,
                     "tracker_id": withheld.tracker_id,
                     "tracker_seq": withheld.tracker_seq,
                     "tracker_head": withheld.tracker_head,
                     "local_seq": withheld.local_seq,
                     "local_head": withheld.local_head}), 0)
    return acceptance_id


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
    rows = conn.execute(
        "SELECT * FROM anchors WHERE state IN ('posted', 'confirmed') "
        "ORDER BY rowid").fetchall()
    comments = adapter.read_comments(issue_key)
    ours, foreign = _anchors_from(comments, author)
    _report_foreign(store, foreign, at)
    newest = ours[-1] if ours else None
    tracker = (newest[1][0], newest[1][1], newest[1][2]) if newest else None
    if seq == 0:
        if rows or ours:
            return _withhold(
                store, 0, ledger.EMPTY_HEAD, at,
                "the log is empty but %s: the store cannot vouch for what was "
                "posted" % ("the tracker holds anchor %s at seq %d"
                            % (tracker[0], tracker[1]) if tracker
                            else "%d anchor row(s) remain" % len(rows)),
                poster, tracker=tracker)
        return AnchorPost("empty", "", 0, ledger.EMPTY_HEAD,
                          "nothing to anchor: the log is empty and the tracker "
                          "holds no anchor", None)
    previous = rows[-1] if rows else None
    if previous is not None and previous["state"] == "posted":
        found = _find(ours, previous["id"])
        if found is None:
            # a kill between the row and the comment, or an outage: it did not
            # land, so it is settled and the post goes on
            _settle(store, previous["id"], at, "failed",
                    "no comment for this attempt at the next tick: not posted")
            previous = _newest_confirmed(conn)
    local = (previous["events_seq"], previous["chain_head"]) if previous else None
    if previous is None:
        if ours:
            return _withhold(
                store, seq, head, at,
                "the tracker holds an anchor (%s at seq %d) the store has no "
                "row for" % (tracker[0], tracker[1]), poster, tracker=tracker)
    else:
        if tracker is None:
            return _withhold(
                store, seq, head, at,
                "the store's newest anchor %s (seq %d) is not in the tracker as "
                "a comment by %r" % (previous["id"], previous["events_seq"],
                                     author), poster, local=local)
        accepted = _accepted(conn, tracker, local)
        if accepted is not None:
            # the owner accepted a restored history: the store cannot recompute
            # the tracker's head (it does not hold those events), but it must
            # still recompute its own, and then the current head is posted
            try:
                own = store.recompute_chain(conn, int(accepted["local_seq"]))
            except ifc.InterfaceRefused as exc:
                return _withhold(
                    store, seq, head, at,
                    "the accepted local head does not recompute: %s"
                    % (exc.detail,), poster, tracker=tracker, local=local)
            if own != accepted["local_head"]:
                return _withhold(
                    store, seq, head, at,
                    "the accepted local head %s does not recompute (%s)"
                    % (str(accepted["local_head"])[:12], own[:12]), poster,
                    tracker=tracker, local=local)
            accepted = True
        if accepted is not True and int(tracker[1]) > int(previous["events_seq"]):
            return _withhold(
                store, seq, head, at,
                "the tracker is ahead of the store: its newest anchor is seq %d "
                "(%s), the store's is seq %d (%s); accepting a restored history "
                "is an owner act, recorded with `accept_restored`"
                % (tracker[1], tracker[0], previous["events_seq"],
                   previous["id"]), poster, tracker=tracker, local=local)
        if int(tracker[1]) < int(previous["events_seq"]) \
                or (tracker[0] != previous["id"] and accepted is None):
            return _withhold(
                store, seq, head, at,
                "the store's newest anchor %s (seq %d) is not the tracker's "
                "newest (%s at seq %d)"
                % (previous["id"], previous["events_seq"], tracker[0],
                   tracker[1]), poster, tracker=tracker, local=local)
        try:
            recomputed = store.recompute_chain(conn, int(tracker[1]))                 if accepted is not True else None
        except ifc.InterfaceRefused as exc:
            return _withhold(
                store, seq, head, at,
                "the store does not recompute to the anchor at seq %d: %s"
                % (tracker[1], exc.detail), poster, tracker=tracker, local=local)
        if recomputed is not None and recomputed != tracker[2]:
            return _withhold(
                store, seq, head, at,
                "the tracker holds head %s at seq %d; the rows recompute to %s"
                % (tracker[2], tracker[1], recomputed), poster,
                tracker=tracker, local=local)
        if accepted is not True and previous["chain_head"] != tracker[2]:
            return _withhold(
                store, seq, head, at,
                "the store's row names head %s for %s; the tracker holds %s"
                % (previous["chain_head"], previous["id"], tracker[2]), poster,
                tracker=tracker, local=local)
        if previous["state"] == "posted" and accepted is None:
            low = _find(ours, previous["id"])
            if low is not None:
                _confirm(store, previous["id"], low[0].comment_id, at,
                         "reconciled by key")
                return AnchorPost(
                    "confirmed", previous["id"], previous["events_seq"],
                    previous["chain_head"],
                    "reconciled by key: the write landed and the reply was lost",
                    low[0].comment_id)
    anchor_id = _next_id(conn, seq)
    with ledger._Unit(conn):
        _record(conn, anchor_id, seq, head, at, poster, "posted")
    key = ledger.KEY_PREFIX + anchor_id
    try:
        delivery = adapter.comment(issue_key, body_for(anchor_id, seq, head),
                                   key)
    except ifc.InterfaceRefused as exc:
        return _settle_after_refusal(store, adapter, issue_key, anchor_id, seq,
                                     head, at, author, exc)
    return _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq,
                                  head, at, author, delivery)


def _find(ours, anchor_id):
    for comment, parsed in ours:
        if parsed[0] == anchor_id:
            return comment, parsed
    return None


def _newest_confirmed(conn):
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()


def _settle_after_refusal(store, adapter, issue_key, anchor_id, seq, head, at,
                          author, exc):
    """An adapter refusal: look the key up, and never leave a blocking row."""
    try:
        comments = adapter.read_comments(issue_key)
    except ifc.InterfaceRefused:
        return AnchorPost("posted", anchor_id, seq, head,
                          "the write is unknown and the tracker cannot be read: "
                          "%s" % (exc,), None)
    ours, _foreign = _anchors_from(comments, author)
    found = _find(ours, anchor_id)
    if found is not None:
        _confirm(store, anchor_id, found[0].comment_id, at,
                 "reconciled by key after a refusal")
        return AnchorPost("confirmed", anchor_id, seq, head,
                          "the write landed and the call refused",
                          found[0].comment_id)
    _settle(store, anchor_id, at, "failed",
            "the tracker refused and holds no such comment: not posted")
    return AnchorPost("failed", anchor_id, seq, head,
                      "the tracker holds no comment for this attempt, so it is "
                      "not posted: %s" % (exc,), None)


def _read_back_and_confirm(store, adapter, issue_key, anchor_id, seq, head, at,
                           author, delivery):
    comments = adapter.read_comments(issue_key)
    ours, _foreign = _anchors_from(comments, author)
    found = _find(ours, anchor_id)
    if found is not None:
        if found[1][1] != int(seq) or found[1][2] != head:
            return _withhold(
                store, seq, head, at,
                "the comment came back with another head: %s at seq %d"
                % (found[1][2], found[1][1]), "governor")
        _confirm(store, anchor_id, found[0].comment_id, at, None)
        return AnchorPost("confirmed", anchor_id, seq, head, "",
                          found[0].comment_id)
    return AnchorPost("posted", anchor_id, seq, head,
                      "the comment is not readable yet as ours",
                      getattr(delivery, "remote_id", None))


def last_confirmed(conn):
    """The newest confirmed anchor row, or None (the `status` renderer's read)."""
    return conn.execute("SELECT * FROM anchors WHERE state='confirmed' "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()
