#!/usr/bin/env python3
"""gov.deadman — the off-machine page when the governor goes quiet (GOV-1).

The governor writes a heartbeat; the dead-man reads it and, when it is older
than 15 minutes, posts the page and **reads the comment back by id**. A page
that was written and not read back is recorded as `written`, not as delivered
(4.3a item 2: delivered = the comment is read back by id).

Two facts this module states and never hides:

* **The delivery is not shown.** The dead-man rule is the tracker's own
  scheduled rule and it is switched on in the owner's W1 sitting (ruling Q8);
  until then the page this module composes and reads back on a fixture is
  recorded with `assured: False`, and the step report says so. A `read_back`
  here proves the page's own path, not that you were told.
* **The restart is the scheduled task's.** This module records that the restart
  belongs to the task setting (`restart: "scheduled_task"`); the task itself is
  registered and probed by P6 (`scripts/install_governor.py`), and no test here
  claims a restart.

The heartbeat reader is this module's own: the governor loads nothing from
`harnesses/` (STO-1), and the dead-man's window (15 minutes) is not the
delegate heartbeat's 60 seconds. A half last line is dropped by
`core/half_line.py`, the one rule for it, so a governor killed mid-write is
still read. Python 3.10, stdlib only.
"""
import hashlib
import json
import sys
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import half_line  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "gov.deadman"
#: V1 k and the S7b row: 15 minutes plus one schedule interval.
STALE_AFTER_S = 900.0
PAGE_KIND = "governor_stale"
DELIVERY = ("written", "read_back", "mismatch", "unknown")


class DeadmanRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def read_heartbeat(path):
    """`(record, status)`: `ok`, `absent`, `empty`, `corrupt`, `unreadable`.

    A file that exists and cannot be read is `unreadable`, never `absent`; a
    half last line is dropped (the expected shape after a kill mid-write).
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    if not raw:
        return None, "empty"
    body, _dropped = half_line.split(raw, True)
    bad = 0
    for line in reversed(body.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(record, dict) and isinstance(record.get("epoch"),
                                                   (int, float)) \
                and not isinstance(record.get("epoch"), bool):
            return record, "ok"
        bad += 1
    return None, "corrupt" if bad else "empty"


def stale(record, now, stale_after_s=STALE_AFTER_S):
    """True/False when the record can be judged; None when it carries no time.

    `None` is not staleness and not freshness: it is reported as UNKNOWN, so a
    heartbeat that cannot be timestamped never turns into a page by itself.
    """
    if record is None:
        return None
    epoch = record.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return None
    return (float(now) - float(epoch)) > float(stale_after_s)


def decide(record, status, now, stale_after_s=STALE_AFTER_S):
    """`{"page": ...}` when the governor is stale, `{"page": None}` otherwise."""
    verdict = stale(record, now, stale_after_s)
    if verdict is None:
        return {"page": None, "status": status, "stale": None,
                "why": "the heartbeat carries no readable time"}
    if not verdict:
        return {"page": None, "status": status, "stale": False}
    silent = float(now) - float(record["epoch"])
    return {"page": PAGE_KIND, "status": status, "stale": True,
            "silent_s": round(silent, 3), "window_s": stale_after_s,
            "pid": record.get("pid"), "stage": record.get("stage")}


def body_for(decision, issue, at):
    """The comment's text: what is stale, and what to look at."""
    return (
        f"The governor has not written a heartbeat for "
        f"{decision.get('silent_s')} s (window {decision.get('window_s')} s, "
        f"seen at {at}).\n\n"
        f"- last stage: {decision.get('stage')!r}\n"
        f"- last pid: {decision.get('pid')!r}\n"
        f"- heartbeat status: {decision.get('status')!r}\n"
        f"- issue: {issue}\n\n"
        f"Restart belongs to the scheduled task (`restart=scheduled_task`); "
        f"this page was composed by the dead-man, whose delivery is not shown "
        f"until the owner switches the rule on (W1).")


def page(decision, *, issue, at, deliver, read_back=None):
    """Compose, deliver, and read the comment back by id.

    `deliver(payload)` returns `{"comment_id": ..., "body_sha256": ...}`;
    `read_back(comment_id)` returns the comment as the tracker holds it
    (`{"id": ..., "body_sha256": ...}`). No id is `unknown`, a different hash is
    `mismatch`, and only the same id with the same body is `read_back`.
    """
    if decision.get("page") != PAGE_KIND:
        raise DeadmanRefused("page", ifc.REQUEST_INVALID,
                             "no stale governor to page about")
    body = body_for(decision, issue, at)
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    payload = {"kind": PAGE_KIND, "issue": issue, "body": body,
               "body_sha256": body_hash, "at": at}
    sent = deliver(payload) or {}
    comment_id = sent.get("comment_id")
    record = {"kind": PAGE_KIND, "issue": issue, "at": at,
              "silent_s": decision.get("silent_s"),
              "body_sha256": body_hash, "comment_id": comment_id,
              "delivery": "unknown", "assured": False,
              "restart": "scheduled_task",
              "read_back": None}
    if not comment_id:
        return record
    if read_back is None:
        record["delivery"] = "written"
        return record
    found = read_back(comment_id) or {}
    record["read_back"] = {"id": found.get("id"),
                           "body_sha256": found.get("body_sha256")}
    if not found or not found.get("id"):
        record["delivery"] = "unknown"
    elif found.get("id") != comment_id:
        record["delivery"] = "mismatch"
    elif found.get("body_sha256") != body_hash:
        record["delivery"] = "mismatch"
    else:
        record["delivery"] = "read_back"
    return record
