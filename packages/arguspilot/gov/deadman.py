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
import os
import sys
import time
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import half_line  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "gov.deadman"
#: V1 k and the S7b row: 15 minutes plus one schedule interval.
STALE_AFTER_S = 900.0
PAGE_STALE = "governor_stale"
PAGE_UNKNOWN = "governor_unknown"
PAGE_KINDS = (PAGE_STALE, PAGE_UNKNOWN)
DELIVERY = ("written", "read_back", "mismatch", "unknown")
#: Where a completed tick leaves its heartbeat, under the governor's state root.
#: The one name: `write_heartbeat` and every reader of it use this.
HEARTBEAT_NAME = "heartbeat.jsonl"
#: Rotation bound. A line is about 140 bytes and a tick is 30 s (a day is under
#: half a megabyte); when the file would exceed this, the last half of the
#: bound is kept and the new line appended. A kill during the rotation leaves
#: either the old file or the new one (`os.replace`), never half a file.
MAX_HEARTBEAT_BYTES = 512 * 1024


def heartbeat_path(state_root):
    """The heartbeat file of one governor root, as the dead-man reads it."""
    return Path(state_root) / HEARTBEAT_NAME


def write_heartbeat(state_root, *, pid=None, stage="tick", tick=None, at=None,
                    epoch=None):
    """Append one completed tick's heartbeat; the one writer of this file.

    Written **last** in a tick: a tick that refused, was killed or never
    finished leaves no line, so a stale file is what a hung or restart-looping
    governor shows. The append is one `os.write` on a file opened for append, so
    a kill between ticks cannot rewrite an earlier line, and a kill inside the
    append leaves a half last line that `read_heartbeat` drops.
    """
    path = heartbeat_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.time() if epoch is None else float(epoch)
    record = {"v": 1, "ts": at, "epoch": stamp,
              "pid": os.getpid() if pid is None else int(pid),
              "stage": str(stage), "tick": tick}
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size + len(line) > MAX_HEARTBEAT_BYTES:
        _rotate(path, size)
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(descriptor, line)
    finally:
        os.close(descriptor)
    return record


def _rotate(path, size):
    """Keep the last half of the file, written whole, then append the new line.

    Best effort: a rotation that cannot run (a reader holding the file, a
    volume that refuses the rename) leaves the file as it was and the append
    still happens, so the bound is missed, never the heartbeat.
    """
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, size - MAX_HEARTBEAT_BYTES // 2))
            tail = stream.read()
        start = tail.find(b"\n")
        body = b"" if start < 0 else tail[start + 1:]
        temporary = path.with_name(path.name + ".new")
        with open(temporary, "wb") as stream:
            stream.write(body)
        os.replace(str(temporary), str(path))
    except OSError:
        return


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
    """True when it is old, False when it is fresh, and **None when it cannot be
    judged** — an epoch that is not a finite number, or one in the future (a
    clock step or a value in the wrong unit). None is never "fresh"."""
    if record is None:
        return None
    epoch = record.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return None
    if epoch != epoch or epoch in (float("inf"), float("-inf")):
        return None
    if isinstance(epoch, int) and epoch.bit_length() > 64:
        return None
    try:
        now = float(now)
        stroke = now - float(epoch)
    except (OverflowError, ValueError, TypeError):
        return None
    if stroke < 0:
        return None
    return stroke > float(stale_after_s)


def decide(record, status, now, stale_after_s=STALE_AFTER_S):
    """What the dead-man may say: `governor_stale`, `governor_unknown`, or no page.

    A heartbeat that is absent, empty, corrupt, unreadable, future-dated or not a
    number is **UNKNOWN**, and UNKNOWN pages: a dead-man that stays silent
    because it cannot read the heartbeat is the failure it exists to prevent.
    """
    if status != "ok":
        return {"page": PAGE_UNKNOWN, "status": status, "stale": None,
                "why": f"the heartbeat is {status}"}
    verdict = stale(record, now, stale_after_s)
    if verdict is None:
        return {"page": PAGE_UNKNOWN, "status": status, "stale": None,
                "why": "the heartbeat's time cannot be judged"}
    if not verdict:
        return {"page": None, "status": status, "stale": False}
    silent = float(now) - float(record["epoch"])
    return {"page": PAGE_STALE, "status": status, "stale": True,
            "silent_s": round(silent, 3), "window_s": stale_after_s,
            "pid": record.get("pid"), "stage": record.get("stage")}


def body_for(decision, issue, at):
    """The comment's text: what the dead-man saw, and what to look at."""
    if decision.get("page") == PAGE_STALE:
        head = (f"The governor has not written a heartbeat for "
                f"{decision.get('silent_s')} s (window "
                f"{decision.get('window_s')} s, seen at {at}).")
    else:
        head = (f"The governor's heartbeat cannot be read: "
                f"{decision.get('why')} (seen at {at}). This is UNKNOWN, not "
                f"healthy.")
    return (
        head + "\n\n"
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
    if decision.get("page") not in PAGE_KINDS:
        raise DeadmanRefused("page", ifc.REQUEST_INVALID,
                             "no governor to page about")
    body = body_for(decision, issue, at)
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    kind = decision.get("page")
    payload = {"kind": kind, "issue": issue, "body": body,
               "body_sha256": body_hash, "at": at}
    sent = deliver(payload) or {}
    comment_id = sent.get("comment_id")
    record = {"kind": kind, "issue": issue, "at": at,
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
