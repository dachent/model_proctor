#!/usr/bin/env python3
"""durable_tracker — the strict fake tracker on a file, so it outlives a process.

`adapter_doubles.StrictTracker` keeps its tickets, comments and intent keys in
its own memory: a governor run as a process of its own (S7b's smoke) writes a
page, exits, and the next tick's process looks up a key in a tracker that never
saw it. That is not the shipped behaviour the smoke is meant to measure, so this
class is the same tracker with one difference: every write lands in a JSON file
and the next reader sees it.

One file, one writer at a time (the governor takes the governor mutex; the
smoke's rule runner runs between ticks), written through a temporary file and
`os.replace`, so a kill during a write leaves the old file whole. The seed is
`StrictTracker`'s own (the same tickets and settings the unit tests use), plus
whatever `seed_tickets` the caller adds — a smoke injects its work items there.

Stdlib only, Python 3.10.
"""
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_CORE_TESTS = _REPO / "core" / "tests"
for _path in (_REPO / "core", _CORE_TESTS, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402


class JsonTracker(adapter_doubles.StrictTracker):
    """The strict tracker, its state in one JSON file (one writer at a time)."""

    def __init__(self, path, seed_tickets=None):
        super().__init__()
        self.path = Path(os.path.abspath(str(path)))
        for key, state in (seed_tickets or {}).items():
            body = state if isinstance(state, dict) else {"state": state}
            self.tickets[key] = ifc.TicketView(
                key, body.get("state") or "In Progress",
                int(body.get("revision") or 0), title=body.get("title"),
                body=body.get("body"), dependencies=tuple(
                    body.get("dependencies") or ()))
        if self.path.is_file():
            self._load()
        else:
            self._save()
        self.seeded = sorted(
            key for key in (seed_tickets or {}) if key in self.tickets)

    # -- persistence ------------------------------------------------------
    def _dump(self):
        return {
            "tickets": {key: asdict(one) for key, one in self.tickets.items()},
            "comments": {key: [asdict(one) for one in rows]
                         for key, rows in self.comments.items()},
            "keys": {key: asdict(one) for key, one in self.keys.items()},
            "fields": {"%s\u001f%s" % pair: dict(value)
                       for pair, value in self.fields.items()},
            "fields_by_key": {key: list(value)
                              for key, value in self.fields_by_key.items()},
            "plans": {key: asdict(one) for key, one in self.plans.items()},
            "comment_seq": self._comment,
        }

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporal = self.path.with_name(self.path.name + ".tmp")
        for attempt in range(6):
            try:
                temporal.write_text(json.dumps(self._dump(), indent=1,
                                               sort_keys=True),
                                    encoding="utf-8")
                os.replace(str(temporal), str(self.path))
                return str(self.path)
            except OSError:                    # a reader holds it: try again
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _load(self):
        body = json.loads(self.path.read_text(encoding="utf-8"))
        self.tickets = {}
        for key, one in (body.get("tickets") or {}).items():
            one = dict(one)
            one["dependencies"] = tuple(one.get("dependencies") or ())
            self.tickets[key] = ifc.TicketView(**one)
        self.comments = {key: [ifc.Comment(**row) for row in rows]
                         for key, rows in (body.get("comments") or {}).items()}
        self.keys = {key: ifc.Found(**one)
                     for key, one in (body.get("keys") or {}).items()}
        self.fields = {}
        for pair, value in (body.get("fields") or {}).items():
            key, field = pair.split("\u001f", 1)
            self.fields[(key, field)] = dict(value)
        self.fields_by_key = {key: tuple(value) for key, value
                              in (body.get("fields_by_key") or {}).items()}
        self.plans = {key: ifc.PlanView(**one)
                      for key, one in (body.get("plans") or {}).items()}
        self._comment = int(body.get("comment_seq") or 0)

    def reload(self):
        """Re-read the file (the smoke's reader, between two governor runs)."""
        if self.path.is_file():
            self._load()
        return self

    # -- the writes that must be seen by the next process -----------------
    def comment(self, key, body, intent_key):
        answer = super().comment(key, body, intent_key)
        self._save()
        return answer

    def transition(self, key, state, source_id, intent_key):
        answer = super().transition(key, state, source_id, intent_key)
        self._save()
        return answer

    def set_field(self, key, field, value, expected_version, intent_key):
        answer = super().set_field(key, field, value, expected_version,
                                   intent_key)
        self._save()
        return answer

    def publish_plan(self, key, plan, expected_version, intent_key):
        answer = super().publish_plan(key, plan, expected_version, intent_key)
        self._save()
        return answer

    # -- the smoke's own acts (the platform's, not the governor's) --------
    def finish(self, key, state="DONE"):
        """The ticket goes quiet: the way an owner or the lane's own work ends it."""
        ticket = self._ticket(key)
        self.tickets[key] = ifc.TicketView(
            ticket.key, state, ticket.revision + 1, title=ticket.title,
            body=ticket.body, dependencies=ticket.dependencies)
        self._save()
        return self.tickets[key]

    def comment_rows(self, key):
        self.reload()
        return [dict(id=one.comment_id, body=one.body, key=one.key,
                     at=one.at) for one in self.comments.get(key, ())]

    def page_comments(self, key, word="bvh:page:"):
        return [one for one in self.comment_rows(key)
                if word in str(one.get("body") or "")]
