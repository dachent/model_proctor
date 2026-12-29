#!/usr/bin/env python3
"""fake_tracker — TEST CODE ONLY: the one fake `TrackerAdapter` (TRK-2).

The frozen suite runs against it (`core/tests/test_fake_adapters.py`, through
`core/conformance.py`), and P3's readiness, P4's plan home and P8's preflight
build their fixtures on it. It is not part of the product and must not be:
`core/tests/test_no_fake_import.py` parses every product module and fails on an
import of this file or of the `fakes` directory.

What it is built to show, because the rules it stands in for are proved here:

  * **The board, filtered before it is paged.** `list_ready` answers one page of
    the selection's unfinished tickets per call, from the query's `page` and
    `page_size`; it caps the size at two however much a reader asks for, so a
    reader that treats a short page as the end loses the rest in silence. It
    judges nothing — a blocked ticket and a cycle member are offered like any
    other — and it counts the pages it served (`pages_read`, `pages_served`), so
    a conformance run that reads a part and calls it a board fails (TRK-1).
  * **A link in both directions.** PROJ-4 and PROJ-5 depend on each other: the
    fixture's cycle. Both are offered on the board — the adapter judges nothing,
    and refusing a cycle is `core/readiness.py`'s — and PROJ-11 is the ticket
    whose link cannot be read, so reading it refuses rather than answering "no
    dependencies".
  * **Settings with their state.** The tracker states `done_statuses` with one
    `owner_only:<status>` per name, one of the conditions `unknown` (readable,
    outcome not shown), so a consumer cannot pass by reading "all present"
    (CFG-2, R22).
  * **A field write over a version, one per key.** `set_field` holds one value
    per ticket and field over the version that was read, leaves its key in a note
    comment, and a lookup answers the hash of the value alone; the same key with
    the same arguments returns the delivery it made, and
    any other write under that key is `DUPLICATE_EVENT` (PLN-4's replay).

No network, no policy, no clock: every value is invented and every state is in
this file. Stdlib only, Python 3.10.
"""
import hashlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(os.path.dirname(_HERE))     # core/tests/fakes -> core
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import interfaces as ifc  # noqa: E402

PAGE_CAP = 2
TICKET = "PROJ-1"
READY = (TICKET, "PROJ-7", "PROJ-8")
CYCLE = ("PROJ-4", "PROJ-5")
ASSIGNMENT_FIELD = "assignment"
# What publish_plan takes as its expected_version for a first publish: the
# version a home that holds no plan answers with.
FIRST_VERSION = ""


def _moves(current, state):
    """Is `current` -> `state` a legal move in the ticket table (or no move)?"""
    import state_schema as schema
    return state == current or state in schema.TICKET_TRANSITIONS.get(current, ())


def _value_hash(value):
    """The hash a field write's Found carries: the value, alone."""
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


DONE_KEYS = ("PROJ-2", "PROJ-3", "PROJ-9")


def _open(tickets, keys):
    """The board: the selection's tickets that are not finished.

    Finished is the fixture's own set, not a text: a platform's status words are
    its own (`In Progress`), and whether a ticket is done is the config's call.
    """
    return [tickets[key] for key in keys
            if key in tickets and key not in DONE_KEYS]


class FakeTracker:
    """A tracker in memory: five open tickets, two finished, a cycle, a board."""

    def __init__(self):
        self.page_size = PAGE_CAP
        self.pages_served = []
        self.tickets = {
            TICKET: ifc.TicketView(TICKET, "In Progress", 2, title="the fixture ticket",
                                   body="the ticket body"),
            "PROJ-7": ifc.TicketView("PROJ-7", "CODING", 1,
                                     dependencies=("PROJ-1",)),
            "PROJ-8": ifc.TicketView("PROJ-8", "CODING", 1),
            "PROJ-4": ifc.TicketView("PROJ-4", "CODING", 1,
                                     dependencies=("PROJ-5",)),
            "PROJ-5": ifc.TicketView("PROJ-5", "CODING", 1,
                                     dependencies=("PROJ-4",)),
            "PROJ-2": ifc.TicketView("PROJ-2", "DONE", 3),
            "PROJ-3": ifc.TicketView("PROJ-3", "DONE", 3),
            "PROJ-9": ifc.TicketView("PROJ-9", "DONE", 3),
        }
        # a ticket whose blocks link the transport cannot read
        self.unreadable_link = {"PROJ-11"}
        self.settings = {"done_statuses": ("present", "Done\nWon't Do"),
                         "owner_only:Done": ("present", "owner only"),
                         "owner_only:Won't Do": ("present", "owner only"),
                         "transition_automations_off": ("present", None),
                         "smart_commits_off": ("unknown", None)}
        self.comments = {}
        self.plans = {TICKET: ifc.PlanView("comment:1", "d", "v1")}
        self.fields = {}
        self.fields_by_key = {}
        self.keys = {}
        self.pages_read = 0
        self.writes = 0
        self._plan_writes = 100

    def contract_seed(self):
        return {"ticket_key": TICKET,
                "planless_key": "PROJ-7",
                "board_keys": ("PROJ-1", "PROJ-2", "PROJ-3", "PROJ-9",
                               "PROJ-7", "PROJ-4", "PROJ-8"),
                "open_keys": ("PROJ-1", "PROJ-7", "PROJ-4", "PROJ-8"),
                "cycle_keys": CYCLE,
                "blocked_pairs": (("PROJ-7", "PROJ-1"),),
                "unreadable_link_key": "PROJ-11",
                "field_name": ASSIGNMENT_FIELD,
                "raw_states": {TICKET: "In Progress"},
                "unwritable_field": "estimate",
                "second_ticket_key": "PROJ-8",
                "tracker_settings": {name: state
                                     for name, (state, _value)
                                     in self.settings.items()}}

    # -- reads ------------------------------------------------------------
    def read_ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        if key in self.unreadable_link:
            raise ifc.InterfaceRefused(
                "TrackerAdapter", "read_ticket", ifc.ADAPTER_UNKNOWN,
                f"{key}: its blocks link cannot be read, so its dependencies "
                "are not known")
        if key not in self.tickets:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        return self.tickets[key]

    def list_ready(self, query):
        """One page of the board: the selection's unfinished tickets, then a page.

        The filter runs before the paging, so a page before the last one is never
        empty; the server caps the size at two whatever a reader asks for.
        """
        if not isinstance(query, dict) or not query.get("keys"):
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        page = 1 if query.get("page") is None else query.get("page")
        size = PAGE_CAP if query.get("page_size") is None else query.get("page_size")
        if type(page) is not int or page < 1 or type(size) is not int or size < 1:
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_REFUSED,
                                       "page and page_size are positive integers")
        # the server caps the size below what a reader may ask for
        size = min(size, PAGE_CAP)
        board = _open(self.tickets, query["keys"])
        ready = board[(page - 1) * size:page * size]
        self.pages_read += 1
        self.pages_served.append([ticket.key for ticket in ready])
        return ready

    def read_comments(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ARGUMENT_MISSING)
        return list(self.comments.get(key, ()))

    def read_plan(self, key):
        """The plan, or the empty answer for a ticket whose home holds none."""
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ARGUMENT_MISSING)
        plan = self.plans.get(key)
        if plan is not None:
            return plan
        if key in self.tickets:
            return ifc.PlanView("", "", FIRST_VERSION, None)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                   ifc.ADAPTER_UNKNOWN, key)

    def read_settings(self):
        return [ifc.SettingView(name, state, value)
                for name, (state, value) in sorted(self.settings.items())]

    def lookup_by_key(self, intent_key):
        """The object, with a field write's hash taken from the value read now."""
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        found = self.keys.get(intent_key)
        if found is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        if found.kind != "field":
            return found
        key, field = str(found.remote_id)[len("field:"):].split(":", 1)
        current = self.fields.get((key, field), {"value": ""})["value"]
        return ifc.Found(found.key, found.remote_id, "field",
                         body_hash=_value_hash(current))

    def validate_delivery(self, key, expected):
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        if expected.key:
            found = self.lookup_by_key(expected.key)
            if expected.remote_id and found.remote_id != expected.remote_id:
                raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                           ifc.ADAPTER_UNKNOWN, key)
        return expected

    # -- writes -----------------------------------------------------------
    def comment(self, key, body, intent_key):
        if not key or not body:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.INTENT_KEY_REQUIRED)
        self.read_ticket(key)
        spent = self.keys.get(intent_key)
        if spent is not None:
            if spent.kind != "comment":
                raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                           ifc.DUPLICATE_EVENT,
                                           f"{intent_key} already wrote another")
            written = [one for one in self.comments.get(key, ())
                       if one.key == intent_key]
            if written and written[0].body != body:
                raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                           ifc.DUPLICATE_EVENT,
                                           f"{intent_key} already wrote another")
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id=spent.remote_id,
                                read_back=body or "")
        self.writes += 1
        comment = ifc.Comment("c-%d" % self.writes, "author-1",
                              "2026-12-24T00:00:00", body=body,
                              key=intent_key)
        self.comments.setdefault(key, []).append(comment)
        self.keys[intent_key] = ifc.Found(intent_key, comment.comment_id,
                                          "comment")
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=comment.comment_id, read_back=body)

    def transition(self, key, state, source_id, intent_key):
        if not key or not source_id:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.INTENT_KEY_REQUIRED)
        ticket = self.read_ticket(key)
        # a platform's own status text maps to the vocabulary word it means
        current = "CODING" if ticket.state == "In Progress" else ticket.state
        if state in ifc.TICKET_STATES and not _moves(current, state):
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        if state not in ifc.TICKET_STATES:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        self.tickets[key] = ifc.TicketView(
            ticket.key, state, ticket.revision + 1, title=ticket.title,
            body=ticket.body, dependencies=ticket.dependencies,
            plan_locator=ticket.plan_locator, plan_digest=ticket.plan_digest)
        self.keys[intent_key] = ifc.Found(intent_key, "transition-" + key,
                                          "transition")
        return ifc.Delivery("read_back", key=intent_key, read_back=state)

    def publish_plan(self, key, plan, expected_version, intent_key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.INTENT_KEY_REQUIRED)
        self.read_ticket(key)
        current = self.plans.get(key)
        version = FIRST_VERSION if current is None else current.version
        if version != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       f"the tracker is at {version!r}")
        self.plans[key] = self._stored_plan(key, plan)
        self.keys[intent_key] = ifc.Found(intent_key, "plan-" + key, "plan")
        return ifc.Delivery("read_back", key=intent_key,
                            read_back=plan.digest)

    def _stored_plan(self, key, plan):
        """The plan as the tracker holds it: a published plan names a locator.

        An outbound plan may carry `locator=""`; a platform gives the object it
        created its own id, and a home whose locator reads back empty is
        indistinguishable from a home with no plan.
        """
        # the platform gives the plan its own locator **and its own token**, so
        # the token moves on every publish and an old token is a lost update
        self._plan_writes += 1
        locator = plan.locator or "comment:%s-%d" % (key.lower(),
                                                     self._plan_writes)
        return ifc.PlanView(locator, plan.digest,
                            "v%d" % self._plan_writes, plan.body)

    def set_field(self, key, field, value, expected_version, intent_key):
        """One value per ticket and field, over the version that was read."""
        if not key or not field or not value:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.INTENT_KEY_REQUIRED)
        self.read_ticket(key)
        if field != ASSIGNMENT_FIELD:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ADAPTER_REFUSED, field)
        spent = self.fields_by_key.get(intent_key)
        if spent is not None:
            if spent != (key, field, value):
                raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                           ifc.DUPLICATE_EVENT,
                                           f"{intent_key} already wrote another")
            return self._field_delivery(key, field, value, intent_key)
        current = self.fields.setdefault(
            (key, field), {"value": "", "version": "0"})
        if current["version"] != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.VERSION_CONFLICT,
                                       f"the field is at version "
                                       f"{current['version']!r}")
        current["value"] = value
        current["version"] = str(int(current["version"] or 0) + 1)
        self.fields_by_key[intent_key] = (key, field, value)
        # the key lives in a note comment, written after the field
        self.writes += 1
        note = ifc.Comment("c-%d" % self.writes, "author-1",
                           "2026-12-24T00:00:00", body=value, key=intent_key)
        self.comments.setdefault(key, []).append(note)
        return self._field_delivery(key, field, value, intent_key)

    def _field_delivery(self, key, field, value, intent_key):
        remote_id = "field:%s:%s" % (key, field)
        # no hash is kept: the answer carries the hash of the value **read now**
        self.keys[intent_key] = ifc.Found(intent_key, remote_id, "field")
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=value)

    def read_field(self, key, field):
        if not key or not field:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ARGUMENT_MISSING)
        self.read_ticket(key)
        if field != ASSIGNMENT_FIELD:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ADAPTER_REFUSED, field)
        current = self.fields.setdefault(
            (key, field), {"value": "", "version": "0"})
        return ifc.FieldView(current["value"], current["version"])
