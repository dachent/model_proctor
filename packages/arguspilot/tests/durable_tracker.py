#!/usr/bin/env python3
"""durable_tracker — the strict tracker with its comments in a file (S7b-1).

`adapter_doubles.StrictTracker` keeps a comment in memory, so a governor killed
between its intent and its read-back loses the object with the process: the
next tick reads an empty tracker and a "no second remote write for one key"
test would measure the test double's death, not the governor's behaviour. This
double keeps exactly the two facts the governor's page path reads back — the
comments of a ticket and the object a key names — in one JSON-lines file, so a
killed child and the process after it share them (the shape `anchor_kit`'s
`FileTracker` uses for the same reason).

Two knobs, both for the smoke (S7b-1), both off by default:

* `reply_delay_s` — after the comment is appended and fsynced, the call sleeps
  this long before it answers. That is the window "the intent is written and the
  reply is not read": a kill in it leaves a landed comment and an open intent,
  which is what the next tick must settle without a second comment.
* `signal_dir` — when given, a write drops `<intent key>.written` there after
  the append, so a driver has a file to watch instead of polling the tracker.

Everything else (tickets, plans, fields, settings, transitions) is the base
class's, in memory: the smoke does not write those, and a stale copy of them
would be a second source of truth.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
if str(_REPO / "core") not in sys.path:
    sys.path.insert(0, str(_REPO / "core"))
if str(_REPO / "core" / "tests") not in sys.path:
    sys.path.insert(0, str(_REPO / "core" / "tests"))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "DurableTracker"


class DurableTracker(adapter_doubles.StrictTracker):
    """The strict tracker with its comments and keys in one file."""

    def __init__(self, path, reply_delay_s=0.0, signal_dir=None):
        super().__init__()
        self.path = Path(path)
        self.reply_delay_s = float(reply_delay_s or 0.0)
        self.signal_dir = None if signal_dir is None else Path(signal_dir)
        self._lock = threading.Lock()
        self._seq = 0
        self._load()

    # -- the file ----------------------------------------------------------
    def _load(self):
        """Rebuild the comments and keys the file holds; a half line is dropped."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return
        for line in raw.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                body = json.loads(line)
            except ValueError:
                continue                       # a half last line from a kill
            if not isinstance(body, dict):
                continue
            key = body.get("key")
            comment_id = body.get("comment_id")
            ticket = body.get("ticket")
            if not key or not comment_id or not ticket:
                continue
            comment = ifc.Comment(comment_id, body.get("author") or "bot",
                                  body.get("at") or "", body.get("body") or "",
                                  key=key)
            self.comments.setdefault(ticket, []).append(comment)
            self.keys[key] = ifc.Found(key, comment_id, "comment")
            self._seq += 1

    def _append(self, key, ticket, body, comment_id):
        record = {"key": key, "ticket": ticket, "comment_id": comment_id,
                  "body": body, "at": "2026-12-22T00:00:00", "author": "bot",
                  "body_sha256": hashlib.sha256(
                      body.encode("utf-8", "surrogatepass")).hexdigest()}
        line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        descriptor = os.open(str(self.path),
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(descriptor, line)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if self.signal_dir is not None:
            self.signal_dir.mkdir(parents=True, exist_ok=True)
            marker = self.signal_dir / ("%s.written" % key.replace("/", "_"))
            marker.write_text("written\n", encoding="utf-8")
        return record

    # -- the one write the governor's page path makes ----------------------
    def comment(self, key, body, intent_key):
        if not key or not body:
            raise ifc.InterfaceRefused(INTERFACE, "comment",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused(INTERFACE, "comment",
                                       ifc.INTENT_KEY_REQUIRED)
        self._ticket(key)
        with self._lock:
            spent = self.keys.get(intent_key)
            if spent is not None and spent.kind == "comment":
                return ifc.Delivery("read_back", key=intent_key,
                                    remote_id=spent.remote_id, read_back=body)
            self._seq += 1
            comment_id = "c-%s-%03d" % (time.strftime("%Y%m%dT%H%M%S"),
                                        self._seq)
            comment = ifc.Comment(comment_id, "bot", "2026-12-22T00:00:00",
                                  body=body, key=intent_key)
            self.comments.setdefault(key, []).append(comment)
            self.keys[intent_key] = ifc.Found(intent_key, comment_id, "comment")
            self._append(intent_key, key, body, comment_id)
        if self.reply_delay_s > 0:
            time.sleep(self.reply_delay_s)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=comment_id, read_back=body)

    # -- for the driver's own reading -------------------------------------
    def written(self):
        """Every comment the file holds, oldest first: (ticket, key, id, body)."""
        out = []
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return out
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                body = json.loads(line)
            except ValueError:
                continue
            out.append((body.get("ticket"), body.get("key"),
                        body.get("comment_id"), body.get("body")))
        return out
