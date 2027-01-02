#!/usr/bin/env python3
"""durable_tracker — the strict fake tracker on one file, so it outlives a process.

`adapter_doubles.StrictTracker` keeps its tickets, comments and intent keys in
its own memory: a governor run as a process of its own (S7b's smoke) writes a
page, exits, and the next tick's process looks up a key in a tracker that never
saw it. That is not the shipped behaviour the smoke measures, so this class is
the same tracker with its state in one JSON file that every process reads.

The file is the world's one remote, and it is the join's one shape (S7b-1
J2): the `fake_tracker` config key is its **path**, nothing else. It carries:

* **one lock** (`<state>.lock`, a Windows byte lock) around every read-modify-
  write, so two processes cannot lose each other's comments; a save is a
  temporary file and `os.replace`, so a kill during a write leaves the old file
  whole;
* **a lookup by key with the content hash** — the `Found` a comment's intent key
  answers carries `body_hash`, so a settle can tell this write from another;
* **a reply delay**, so a smoke can kill a governor after its comment landed and
  before its reply was read. The delay is a setting in a side file beside the
  state (`<state>.delay`, a number of seconds or `{"seconds": n}`), never a
  config key of the governor.

The seed is `StrictTracker`'s own (the same tickets and settings the unit tests
use), plus whatever `seed_tickets` the caller adds — a smoke injects its work
items there.

Stdlib only, Python 3.10.
"""
import contextlib
import hashlib
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
_CORE_TESTS = _REPO / "core" / "tests"
for _path in (_REPO / "core", _CORE_TESTS, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

#: The side file that carries the reply delay; `delay_path` is the one spelling.
DELAY_SUFFIX = ".delay"
LOCK_SUFFIX = ".lock"


def delay_path(path):
    """The side file a smoke writes to open the "reply not read" window."""
    return Path(str(path) + DELAY_SUFFIX)


def _sha(text):
    return hashlib.sha256(str(text or "").encode("utf-8", "surrogatepass")
                          ).hexdigest()


class JsonTracker(adapter_doubles.StrictTracker):
    """The strict tracker, its state in one JSON file (one writer at a time)."""

    def __init__(self, path, seed_tickets=None):
        super().__init__()
        self.path = Path(os.path.abspath(str(path)))
        #: every plan allocation this far side made, in its own order (the count
        #: a node needs when the home keeps only the plan standing now)
        self.plan_log = []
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

    # -- one lock for every writer ----------------------------------------
    @contextlib.contextmanager
    def _locked(self):
        """One byte lock in a side file; a second writer waits, never interleaves."""
        lock = self.path.with_name(self.path.name + LOCK_SUFFIX)
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock, "a+b")
        held = False
        try:
            if os.name == "nt":
                import msvcrt
                for _attempt in range(1200):
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        held = True
                        break
                    except OSError:
                        time.sleep(0.02)
                if not held:
                    raise OSError("the tracker's lock is held elsewhere")
            yield
        finally:
            if held:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            handle.close()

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
            "plan_log": [dict(one) for one in getattr(self, "plan_log", [])],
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

    def _read(self):
        """The file's text; a writer's `os.replace` denies a reader for an instant."""
        for attempt in range(10):
            try:
                return self.path.read_text(encoding="utf-8")
            except PermissionError:            # the other process replaces it now
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _load(self):
        body = json.loads(self._read())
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
        self.plan_log = [dict(one) for one in (body.get("plan_log") or [])]
        self._comment = int(body.get("comment_seq") or 0)

    def reload(self):
        """Re-read the file (the smoke's reader, between two governor runs)."""
        if self.path.is_file():
            self._load()
        return self

    # -- reads see the other process's writes -----------------------------
    def read_ticket(self, key):
        self.reload()
        return super().read_ticket(key)

    def list_ready(self, query):
        self.reload()
        return super().list_ready(query)

    def read_settings(self):
        """The tracker's rules, shown: the world the mission runs on.

        `StrictTracker`'s seed keeps one mandatory setting `unknown` on purpose
        (the middle answer's unit test); the mission's world is a project whose
        settings are in place, and its one seeded fault is the missing *read*
        (`settings/read-missing.json`), which the settings state feeds the CLI.
        """
        self.reload()
        values = {"done_statuses": "Done\nWon't Do",
                  "owner_only:Done": "owner only",
                  "owner_only:Won't Do": "owner only",
                  "transition_automations_off": "owner only",
                  "smart_commits_off": "disabled"}
        return [ifc.SettingView(name, "present", value)
                for name, value in sorted(values.items())]

    def read_comments(self, key):
        self.reload()
        return super().read_comments(key)

    def lookup_by_key(self, intent_key):
        self.reload()
        return super().lookup_by_key(intent_key)

    # -- the reply delay (a side file, never a config key) ----------------
    def reply_delay_s(self):
        """Seconds this tracker waits between writing a comment and answering."""
        try:
            raw = delay_path(self.path).read_text(encoding="utf-8").strip()
        except OSError:
            return 0.0
        if not raw:
            return 0.0
        try:
            body = json.loads(raw)
        except ValueError:
            try:
                return max(0.0, float(raw))
            except ValueError:
                return 0.0
        try:
            return max(0.0, float(body.get("seconds") if isinstance(body, dict)
                                  else body))
        except (TypeError, ValueError):
            return 0.0

    # -- the writes that must be seen by the next process -----------------
    def _mutating(self, call, *args, **kwargs):
        with self._locked():
            self.reload()
            answer = call(*args, **kwargs)
            self._save()
        return answer

    def comment(self, key, body, intent_key):
        with self._locked():
            self.reload()
            answer = super().comment(key, body, intent_key)
            stored = [one for one in self.comments.get(key, ())
                      if getattr(one, "key", None) == intent_key]
            if stored:
                found = self.keys.get(intent_key)
                if found is not None:
                    self.keys[intent_key] = ifc.Found(
                        found.key, found.remote_id, found.kind,
                        body_hash=_sha(stored[-1].body))
            self._save()
        delay = self.reply_delay_s()
        if delay:
            time.sleep(delay)
        return answer

    def transition(self, key, state, source_id, intent_key):
        return self._mutating(super().transition, key, state, source_id,
                              intent_key)

    def set_field(self, key, field, value, expected_version, intent_key):
        return self._mutating(super().set_field, key, field, value,
                              expected_version, intent_key)

    def publish_plan(self, key, plan, expected_version, intent_key):
        """One publication, and the allocation it made, kept on the far side.

        A plan home holds one plan: a second publication under one intent
        overwrites the locator and the version that were there, so the count a
        node has to make ("every copy this far side made for this intent, not the
        one standing now") is only readable from a log of the allocations. This is
        the far side's own memory of what it created, never the governor's claim.
        """
        with self._locked():
            self.reload()
            answer = super().publish_plan(key, plan, expected_version,
                                          intent_key)
            stored = self.plans.get(key)
            if stored is not None:
                self.plan_log.append({
                    "ticket": key, "intent_key": str(intent_key),
                    "locator": str(stored.locator or ""),
                    "version": str(stored.version or ""),
                    "digest": str(stored.digest or "")})
            self._save()
        return answer

    def plan_copies(self, intent_key):
        """Every plan this far side allocated under one intent, oldest first."""
        self.reload()
        return [dict(one) for one in self.plan_log
                if str(one.get("intent_key")) == str(intent_key)]

    # -- the smoke's own acts (the platform's, not the governor's) --------
    def finish(self, key, state="DONE"):
        """The ticket goes quiet: the way an owner or the lane's own work ends it."""
        with self._locked():
            self.reload()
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

    def all_rows(self):
        """Every comment of every ticket, oldest first (the smoke's cross-check)."""
        self.reload()
        rows = []
        for ticket, comments in self.comments.items():
            for one in comments:
                rows.append(dict(ticket=ticket, id=one.comment_id,
                                 body=one.body, key=one.key, at=one.at,
                                 body_hash=_sha(one.body)))
        return rows
