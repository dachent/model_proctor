#!/usr/bin/env python3
"""turns — a finished turn, scanned once; its wake derived from that record.

`docs/steps/S9.md` §v left the seam open: after each finished turn the governor
calls `standing_rules.render_turn(text, turn_id=<turn>)` and
`claim_detector.scan(text, <the turn's reads>)`, and keeps the two refusals in
the turn record. The text comes from the host, the **tail** is kept (a claim and
a question stand at the end of a turn), and only its digest, its length and the
cut are stored — never the text.

Two things live here, and they are told apart:

  * **the record** — `scan()` writes one `turn_check` event per (session, turn),
    once, whatever else happens. Its id is `turn_check:<sid>:<turn>` and its
    entity is the lane; a tick that runs the scan twice writes nothing new.
  * **the effect** — `wake()` reads the question events back and wakes each one
    **once**, unless a wake reason with its own id (`question:<sid>:<turn>`) or a
    hold already stands. Nothing is woken from a scan's return value, so a kill
    between the record and the wake loses nothing and a turn is never taken
    twice (the run that gave wakes `[1, 3, 3, 4]` took one turn's effect twice).

The streak is the lane's **consecutive** question turns up to and including the
one in hand, computed in one SQL pass over the ledger (islands of questions,
broken by a clean turn and by an owner's release of a hold). Past GOV-3's limit
(plan row 137, lesson 58) the lane is held and paged once; the owner's release
starts a new count.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Turns"
TURN_ENTITY = "turn_check"
#: The text the host gives for one turn is read up to this many characters.
TEXT_BOUND = 4000
#: GOV-3's limit (plan row 137, lesson 58): two question turns are resumed, the
#: third is held and paged, and no fourth wake is recorded.
GOV3_LIMIT = 2
#: GOV-2's standing answer for a turn that ends on a question: the lane decides
#: inside its own order, writes the decision down and goes on; an item that is
#: the owner's alone goes to the queue. Sent as a wake reason, once per turn.
STANDING_ANSWER = (
    "Decide inside your order and write the decision down, then go on. An item "
    "that is the owner's alone goes to the queue; do not ask it in the turn.")


class TurnsRefused(RuntimeError):
    """One typed refusal of the turn end; the tick records its code."""

    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError("%r is not a documented refusal code" % (code,))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, call, code,
                                                  ": " + detail if detail else ""))


# -- one pass: the record, then the effect ---------------------------------
def turn_end(governor, report=None, at=None):
    """The lanes' last finished turns, recorded once each, then their wakes."""
    checked = scan(governor, report, at=at)
    woken = wake(governor, report, at=at)
    body = dict(checked)
    body["woken"] = woken
    if woken.get("sent") or woken.get("held"):
        body["state"] = "checked"
    return body


def scan(governor, report=None, at=None):
    """The scan: one `turn_check` event per (session, turn), never a second."""
    body = {"state": "not_due", "turns": []}
    lanes = ((report.dispatch or {}).get("lanes") or {}) if report else {}
    if not lanes or governor.host is None:
        return body
    for lane, view in sorted(lanes.items()):
        if not isinstance(view, dict):
            continue
        sid = view.get("session_id")
        if not sid:
            continue
        try:
            one = _one_turn(governor, lane, sid, at)
        except Exception as exc:               # noqa: BLE001 - one lane's fault
            body["turns"].append({"lane": lane, "state": "refused",
                                  "code": getattr(exc, "code", None)
                                  or ifc.ADAPTER_UNKNOWN,
                                  "detail": "%s: %s" % (type(exc).__name__,
                                                        str(exc)[:200])})
            body["state"] = "named"
            continue
        if one is not None:
            body["turns"].append(one)
    if body["turns"]:
        body["state"] = "checked" if all(
            one.get("state") == "checked" for one in body["turns"]) else "named"
    return body


def _one_turn(governor, lane, sid, at):
    """One session's last finished turn, scanned once (by turn id)."""
    host = governor.host
    record = host.session(sid)
    outcome = getattr(record, "last_turn_outcome", None)
    if outcome is None:
        return None
    turns = list(host.turns(sid) or ())
    turn = turns[-1] if turns else None
    if not isinstance(turn, dict):
        return None
    turn_id = str(turn.get("turn_id") or turn.get("ordinal") or "")
    if not turn_id:
        return None
    text, cut = _turn_text(turn)
    if not text.strip():
        return None
    if _already_checked(governor, sid, turn_id):
        return None
    import claim_detector
    import standing_rules
    import hashlib
    reads, why = _turn_reads(governor, sid)
    if reads is None:
        # GOV-2: no reading for this turn is UNKNOWN, not "every sentence is
        # unbacked"; a claim is only flagged against evidence that was read
        claims = {"state": "unknown", "why": why, "counts": {}}
    else:
        claims = claim_detector.scan(text, reads)
        claims["state"] = "scanned"
    rendered = standing_rules.render_turn(text, turn_id=turn_id)
    halted = rendered != text
    body = {"lane": lane, "sid": sid, "turn_id": turn_id,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text_length": len(text) + cut, "text_cut": cut,
            "claims": claims.get("counts") or {},
            "claims_state": claims.get("state"),
            "language": {"halt": bool(halted),
                         "notice": (rendered[:200] if halted else None)},
            "state": "checked"}
    effect = turn_effect(body, text)
    if effect is not None:
        body["effect"] = effect
    store = governor.store()
    conn = store.connection()
    event_id = "turn_check:%s:%s" % (sid, turn_id)
    store.append(conn, ifc.Event(
        event_id=event_id, kind="decision", entity_type=TURN_ENTITY,
        entity_id=sid, at=_clock(governor, at), actor="governor",
        actor_role="governor", payload=dict(body, at=_clock(governor, at))),
        store.current_revision(conn, TURN_ENTITY, sid))
    return body


def turn_effect(body, text):
    """What the plan orders for a turn the scan did not find clean.

    * **AUT-6** (line 166): unbacked completion vocabulary is **counted** — the
      counts live in the ledger record (and in `status`), and a page per turn is
      what this harness was built against. No page.
    * **GOV-2** (line 136): a turn that ends on a question left the work open,
      so the governor **resumes** the lane in the same session through the queue,
      with the lane's standing answer, once per turn; only after GOV-3's limit is
      the lane held and paged once.
    """
    claims = body.get("claims") or {}
    if body.get("claims_state") == "scanned" and int(claims.get("flagged") or 0):
        return {"kind": "counted",
                "counts": dict(claims),
                "reason_id": None}
    lines = [one.strip() for one in str(text or "").splitlines() if one.strip()]
    if lines and lines[-1].endswith("?"):
        return {"kind": "resume",
                "reason_id": "question:%s:%s" % (body.get("sid"),
                                                 body.get("turn_id")),
                "text": STANDING_ANSWER}
    return None


def _turn_text(turn):
    """The turn's own text, joined; the **tail** is kept (a claim and a question
    stand at the end of a turn) and the number of characters cut is reported."""
    parts = []
    for item in turn.get("items") or ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    text = "\n".join(parts)
    cut = max(0, len(text) - TEXT_BOUND)
    return text[cut:], cut


def _turn_reads(governor, sid):
    """The turn's reads, from the session's wire; (None, why) when unreadable."""
    import claim_detector
    import glob
    import json
    folder = os.path.join(governor.state, "ended")
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            marker = json.loads(open(path, encoding="utf-8").read())
        except (OSError, ValueError):
            continue
        if isinstance(marker, dict) and marker.get("sid") == sid \
                and isinstance(marker.get("log"), str):
            try:
                return claim_detector.reads_from_wire(marker["log"]), None
            except claim_detector.ClaimRefused as exc:
                return None, "the wire cannot be read: %s" % (exc.code,)
    return None, "the session's wire is not known here, so its reads are not read"


def _already_checked(governor, sid, turn_id):
    row = governor.store().connection().execute(
        "SELECT 1 FROM events WHERE entity_type=? AND entity_id=? AND id=?",
        (TURN_ENTITY, sid, "turn_check:%s:%s" % (sid, turn_id))).fetchone()
    return row is not None


def _clock(governor, at=None):
    import clock
    return clock.now(at if at is not None else governor.now())


# -- the sweep: the wake, derived from the record --------------------------
#: One query: every question turn with that lane's streak up to and including it.
#: The islands are broken by a clean turn and by an owner's release of a hold, so
#: a release starts a new count and a clean turn does the same.
QUESTIONS_SQL = """
WITH marks AS (
    SELECT seq, id, entity_id AS lane, 0 AS q
      FROM events
     WHERE entity_type = 'wake_reason'
       AND json_extract(payload, '$.state') = 'released'
    UNION ALL
    SELECT seq, id, json_extract(payload, '$.lane') AS lane,
           CASE WHEN json_extract(payload, '$.effect.kind') = 'resume' THEN 1
                ELSE 0 END AS q
      FROM events
     WHERE entity_type = 'turn_check'
),
islands AS (
    SELECT seq, id, lane, q,
           SUM(CASE WHEN q = 1 THEN 0 ELSE 1 END)
             OVER (PARTITION BY lane ORDER BY seq) AS island
      FROM marks
),
streaks AS (
    SELECT seq, id, lane,
           ROW_NUMBER() OVER (PARTITION BY lane, island ORDER BY seq) AS streak
      FROM islands
     WHERE q = 1
)
SELECT s.seq, s.id AS event_id, s.lane, s.streak,
       json_extract(e.payload, '$.effect.reason_id') AS reason_id
  FROM streaks s
  JOIN events e ON e.id = s.id
 ORDER BY s.seq
"""


def questions(conn):
    """Every question turn with its lane's streak at that point (one query)."""
    try:
        rows = conn.execute(QUESTIONS_SQL).fetchall()
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        raise TurnsRefused("questions", getattr(exc, "code", None)
                           or ifc.SCHEMA_REFUSED,
                           "the question turns cannot be read: %s: %s"
                           % (type(exc).__name__, str(exc)[:200])) from None
    return [{"event_id": row["event_id"], "lane": row["lane"],
             "reason_id": row["reason_id"],
             "streak": int(row["streak"] or 0)} for row in rows]


def wake(governor, report=None, at=None):
    """Wake each question turn once, unless a reason or a hold already stands.

    The effect is read from the **records**, never from a scan's return value: a
    turn whose record exists and whose wake does not is woken now, and a turn
    already woken (a reason with its id, in any state) is not woken again. Past
    GOV-3's limit the lane is held and paged once, and the owner's release is
    what starts a new count.
    """
    import json
    import reasons
    conn = governor.store().connection()
    store = governor.store()
    known = set()
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type=?", (reasons.ENTITY,)).fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("reason_id"):
            known.add(body["reason_id"])
    sent, held, paged = [], [], []
    for one in questions(conn):
        # the wake's id is the effect's own (), not the
        # record's: a record is a fact, a wake is the answer to it
        lane, reason_id = one["lane"], one["reason_id"] or one["event_id"]
        if reason_id in known:
            continue
        if reasons.held(conn, lane):
            continue
        if one["streak"] > GOV3_LIMIT:
            reasons.hold(store, conn, lane, reason_id,
                         "the lane ended %d turns in a row on a question "
                         "(GOV-3's limit is %d)" % (one["streak"], GOV3_LIMIT),
                         at=at)
            held.append({"lane": lane, "reason_id": reason_id,
                         "streak": one["streak"]})
            paged.append(_page_limit(governor, report, lane, one["streak"], at))
            continue
        reasons.record(store, conn, lane, "turn_ended", reason_id,
                       STANDING_ANSWER, at=at,
                       detail="the turn ended on a question (GOV-2's resume)")
        sent.append({"lane": lane, "reason_id": reason_id,
                     "streak": one["streak"]})
    return {"state": "swept", "sent": sent, "held": held,
            "paged": [one for one in paged if one]}


def _page_limit(governor, report, lane, streak, at):
    """One page per lane and condition: the streak's own limit, said once."""
    import dispatch
    return dispatch.page_condition(
        governor, report, "turn_question_limit", [("lane", lane)],
        "The lane %r has ended %d turns in a row on a question; it is held for "
        "the owner (GOV-2, GOV-3)." % (lane, streak), at)
