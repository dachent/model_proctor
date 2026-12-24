"""Jira tracker adapter: the `TrackerAdapter` of `core/interfaces.py`, over the
port's live calls.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/jira_plan.py (the live read path; this module adds the tracker
surface S6 needs and no second transport).

What is fixed by `core/interfaces.py` (TRK-2) and kept here without change:

  * `read_ticket` binds the key it was asked for. A view that answers another
    ticket is `adapter_unknown`, never evidence for this one.
  * every write carries an intent key (`bvh:<intent id>`, LED-4). A transition
    posts its note with that key in the comment body, so `lookup_by_key` can find
    the object again and a lost reply is settled by a read rather than a second
    write.
  * `lookup_by_key` reports the kind the write reported: `transition` for a
    status write. It reads the comment that carries the key and hashes that body,
    which is the hash `core/remote_writes.py` computed before the call.
  * a state outside `state_schema.TICKET_STATES` is `illegal_transition` before
    any call is made: the ledger's ticket vocabulary is the one this adapter
    speaks. Mapping those states onto a project's workflow is a project reading
    (V1) and is not invented here.

The transport is one object with five calls (`view`, `comments`, `search`,
`comment`, `transition`). `AccliTransport` is the live one and goes through the
port's admitted transport, `jira_plan._live_acli` -- so a swapped-in callable
elsewhere in the process cannot produce a "live" answer here. A supplied
transport is admitted only while `ARGUS_SELFTEST` carries this module's own
process token (the port's C0 rule); the live CLI's `--scene` mode is the one
caller that does that, and it is the module's own offline check.

HYPOTHESIS (the plan's own, C's last row): the `acli` call shapes in
`LIVE_CALLS` are the port's reading of the tool, not a measured surface: this
step makes no live call. The shapes are in one table so one measurement settles
all of them.

Stdlib only, Python 3.10.
"""
import hashlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, os.pardir, os.pardir, "core")
for _path in (_HERE, os.path.abspath(_CORE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import jira_plan  # noqa: E402  (the port's one live read path)
import selftest_gate  # noqa: E402
import tracker_text  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "TrackerAdapter"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-adapter-key-binding", "ctl-s6-adapter-ticket-vocabulary")

#: The live calls, in one table (see the HYPOTHESIS above).
LIVE_CALLS = {
    "view": ("view", "{key}", "--json", "--fields", "*all"),
    "comments": ("comment", "list", "--key", "{key}", "--paginate", "--json"),
    "search": ("comment", "list", "--jql", "{jql}", "--paginate", "--json"),
    "comment": ("comment", "add", "--key", "{key}", "--body", "{body}", "--json"),
    "transition": ("transition", "{key}", "--status", "{status}", "--json"),
    "set_field": ("field", "set", "--key", "{key}", "--field", "{field}",
                  "--value", "{value}", "--json"),
    "settings": ("settings", "--json"),
}

_SELFTEST_TOKEN = selftest_gate.mint()


def selftest_token():
    """This module's process-local token for an injected transport."""
    return _SELFTEST_TOKEN


def _selftest_mode():
    raw = os.environ.get(selftest_gate.ENV, "")
    return _SELFTEST_TOKEN in raw.split(",")


def transition_note(key, state, source_id):
    """The note a status write posts; the wrapper hashes this same text.

    One function, so the body `remote_writes.send` hashes before the call and the
    body the adapter posts (and `lookup_by_key` reads after it) cannot drift. Every
    note starts with its kind, which is how `lookup_by_key` answers with the kind
    of the object it found.
    """
    return "transition: %s -> %s (source %s)" % (key, state, source_id)


def comment_note(key, text):
    """The note a comment posts: its kind, the ticket, then the caller's text."""
    text = text or ""
    return "comment: %s%s" % (key, (" " + text) if text.strip() else "")


def plan_note(key, digest):
    """The note a plan publish posts: its kind, the ticket and the plan's digest."""
    return "plan: %s %s" % (key, digest)


def field_note(key, field, value):
    """The note a field write posts: its kind, the ticket, the field and the value."""
    return "field: %s %s=%s" % (key, field, value)


#: What a keyed object on the tracker can be (TRK-2's `Found.kind`); `field` is
#: S-PLN's `set_field` push, and this adapter recognises it without writing one.
NOTE_KINDS = ("comment", "plan", "transition", "field")
#: The one key form (LED-4); a comment's own text carries it on its last line.
INTENT_PREFIX = "bvh:"


def intent_key_in(text):
    """The intent key a posted object carries, or None.

    `core/remote_writes.py` matches a comment's `key` against the intent's to read
    a duplicate, so the listing has to report the key the text carries -- not the
    ticket the comment stands on.
    """
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith(INTENT_PREFIX) and len(line) > len(INTENT_PREFIX):
            return line
    return None


def kind_of_body(text):
    """The kind a posted object names in its first token, or None."""
    head = (text or "").strip()
    if not head:
        return None
    token = head.splitlines()[0].split(":", 1)[0].strip().lower()
    return token if token in NOTE_KINDS else None


def _text(value):
    if isinstance(value, str):
        return value
    return ""


def _comment_id(value):
    text = _text(value)
    return text or ""


def _description_text(value):
    """A description or comment body as text: ADF is flattened, text is text."""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return jira_plan.text_of(value)
    return ""


def _refused(call, code, exc, key=None):
    """A refusal naming the exception's type, the status and the ticket -- nothing else.

    A transport's own text can carry an address, a token or a host's prose, and a
    `acli` failure carries stderr: the type and a status are what a caller can act
    on, and the key says which ticket it was.
    """
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    detail = type(exc).__name__
    if status is not None:
        detail += " (status %s)" % status
    if key:
        detail += " on %s" % key
    return ifc.InterfaceRefused(INTERFACE, call, code, detail)


class AccliTransport:
    """The port's live calls, each through `jira_plan._live_acli`."""

    def _call(self, name, **fields):
        argv = [part.format(**fields) if "{" in part else part
                for part in LIVE_CALLS[name]]
        return jira_plan._live_acli(argv)

    def view(self, key):
        return jira_plan._bound_ticket(key, self._call("view", key=key))

    def comments(self, key):
        return jira_plan.comments(key, live=True)

    def search(self, jql):
        return self._call("search", jql=jql)

    def comment(self, key, body):
        return self._call("comment", key=key, body=body)

    def transition(self, key, state):
        return self._call("transition", key=key, status=state)

    def set_field(self, key, field, value):
        return self._call("set_field", key=key, field=field, value=value)

    def settings(self):
        return self._call("settings")


class SceneTransport:
    """A transport that answers from one JSON document (`--scene`).

    It is the module's own offline check and the shape CI can supply; it is
    admitted by `JiraTrackerAdapter` only in `ARGUS_SELFTEST` mode, and the
    scene's own writes are kept in memory so a seed can count them.

    Scene shape::

        {"key": "PROJ-7", "state": "INTEGRATE", "revision": 3,
         "summary": "...", "description": "...",
         "comments": [{"id": "1001", "author": "owner-account-1",
                       "created": "2026-12-20T09:00:00", "body": "yes"}],
         "view_key": "PROJ-7",        # what `view` answers (a wrong one refuses)
         "fail": None,                # "view" | "search" | "transition"
         "keep_state": null}          # a state the ticket keeps after a write
    """

    def __init__(self, scene):
        if not isinstance(scene, dict):
            raise ValueError("a scene is an object")
        self.scene = scene
        self.writes = []

    def _fail(self, name):
        if self.scene.get("fail") == name:
            raise RuntimeError("the transport is down: %s" % name)

    def view(self, key):
        self._fail("view")
        return {
            "key": self.scene.get("view_key", self.scene.get("key")),
            "fields": {
                "summary": self.scene.get("summary"),
                "status": {"name": self.scene.get("state")},
                "description": self.scene.get("description") or "",
                **({} if self.scene.get("no_links")
                   else {"issuelinks": [dict(row) for row
                                        in self.scene.get("links") or ()]}),
            },
            "rev": self.scene.get("revision", 0),
        }

    def comments(self, key):
        return [dict(row) for row in self.scene.get("comments") or ()]

    def search(self, jql):
        self._fail("search")
        if self.scene.get("lag_search"):
            return []
        return [dict(row) for row in self.scene.get("comments") or ()
                if jql and jql in (row.get("body") or "")]

    def comment(self, key, body):
        self._fail("comment")
        self.writes.append(("comment", key, body))
        row = {"id": str(1000 + len(self.writes)), "author":
               {"accountId": self.scene.get("bot", "agent-account")},
               "created": "2026-12-20T10:00:00", "body": body}
        self.scene.setdefault("comments", []).append(row)
        if self.scene.get("fail") == "comment_after":
            self.scene["fail"] = None
            raise RuntimeError("the reply was lost")
        return {"id": row["id"]}

    def transition(self, key, state):
        self._fail("transition")
        self.writes.append(("transition", key, state))
        if self.scene.get("keep_state") is None:
            self.scene["state"] = state
        if self.scene.get("fail") == "transition_after":
            self.scene["fail"] = None
            raise RuntimeError("the reply was lost")
        return {"key": key, "state": state}

    def set_field(self, key, field, value):
        self._fail("set_field")
        self.writes.append(("set_field", key, field))
        fields = self.scene.setdefault("fields", {})
        if self.scene.get("keep_field") is None:
            fields[field] = value
        return dict(fields, id="F-%d" % len(self.writes))

    def settings(self):
        self._fail("settings")
        return [dict(row) for row in self.scene.get("settings") or ()]


#: The link Jira uses for "blocks", and the side whose issue must be complete
#: first: `inward` reads `inwardIssue` (that issue blocks this one), `outward`
#: reads `outwardIssue`. A project with another link names it in its config.
DEFAULT_BLOCKS_LINK = {"name": "Blocks", "direction": "inward"}


def blocks_link(configured=None):
    """The configured blocks link, or a refusal: a link read one way is not a rule."""
    if configured is None:
        return dict(DEFAULT_BLOCKS_LINK)
    if not isinstance(configured, dict):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "blocks_link is an object with a name and a "
                                   "direction")
    name = configured.get("name")
    direction = configured.get("direction")
    if not isinstance(name, str) or not name.strip():
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "blocks_link names no link")
    if direction not in ("inward", "outward"):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.PREDICATE_EXPRESSION,
                                   "blocks_link's direction is inward or outward")
    return {"name": name.strip(), "direction": direction}


class JiraTrackerAdapter:
    """`TrackerAdapter` over one transport; the reads bind, the writes carry a key."""

    def __init__(self, transport=None, *, blocks_link_config=None):
        if transport is None:
            transport = AccliTransport()
        elif not _selftest_mode():
            raise RuntimeError(
                "injected_transport_not_permitted_in_production: a transport is "
                "accepted only while ARGUS_SELFTEST carries this module's own "
                "token (C0)")
        self._transport = transport
        self._blocks = blocks_link(blocks_link_config)

    # -- reads -----------------------------------------------------------------
    def read_ticket(self, key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        try:
            payload = self._transport.view(key)
        except Exception as exc:
            raise _refused("read_ticket", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if not isinstance(payload, dict):
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the view is not an object")
        if payload.get("key") != key:
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "requested %s, the tracker returned %r" % (key, payload.get("key")))
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) \
            else {}
        status = fields.get("status")
        state = status.get("name") if isinstance(status, dict) else status
        if not isinstance(state, str) or not state.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "the view carries no readable status (%r)" % (state,))
        description = _description_text(fields.get("description"))
        revision = payload.get("rev", payload.get("revision", 0))
        if isinstance(revision, bool) or not isinstance(revision, int):
            revision = 0
        return ifc.TicketView(
            key=key, state=state, revision=revision,
            title=fields.get("summary"),
            body=description or None,
            dependencies=tuple(self._dependencies(key, fields)),
            plan_digest=(jira_plan.sha256_text(description) if description
                         else None))

    def _dependencies(self, key, fields):
        """The keys that must be complete first, from the configured blocks link.

        A link list that is missing or not a list makes the ticket unreadable: an
        unread set of dependencies is not an empty set. A link of another type is
        no dependency, and a link row that names no issue on the configured side
        is a link that cannot be read.
        """
        links = fields.get("issuelinks")
        if not isinstance(links, list):
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "the ticket's link list cannot be read on %s, so its dependencies "
                "are unknown" % key)
        side = "inwardIssue" if self._blocks["direction"] == "inward" \
            else "outwardIssue"
        found = []
        for row in links:
            if not isinstance(row, dict):
                raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                           ifc.ADAPTER_UNKNOWN,
                                           "a link row on %s is not an object" % key)
            link_type = row.get("type")
            name = link_type.get("name") if isinstance(link_type, dict) else None
            if name != self._blocks["name"]:
                continue
            other = row.get(side)
            if not isinstance(other, dict) or not isinstance(other.get("key"), str):
                raise ifc.InterfaceRefused(
                    INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                    "a %s link on %s names no issue on its %s side, so its "
                    "dependencies are unknown"
                    % (self._blocks["name"], key, self._blocks["direction"]))
            if other["key"] not in found:
                found.append(other["key"])
        return found

    def list_ready(self, query):
        if not isinstance(query, dict) or not query.get("keys"):
            raise ifc.InterfaceRefused(INTERFACE, "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        views = []
        for key in query["keys"]:
            try:
                views.append(self.read_ticket(key))
            except ifc.InterfaceRefused as exc:
                if exc.code != ifc.ADAPTER_UNKNOWN:
                    raise
        return views

    def read_comments(self, key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_comments",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        try:
            rows = self._transport.comments(key)
        except Exception as exc:
            raise _refused("read_comments", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(INTERFACE, "read_comments",
                                       ifc.ADAPTER_UNKNOWN,
                                       "a comment listing is a list")
        out = []
        for row in rows:
            if isinstance(row, dict):
                out.append(self._comment(row, key))
        return out

    @staticmethod
    def _comment(row, key):
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        author_id = (author.get("accountId") or author.get("account_id")
                     or author.get("displayName") or author.get("display_name")
                     or "")
        body = row.get("body")
        try:
            text = tracker_text.flatten(body) if body is not None else None
        except tracker_text.UnreadableText as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "read_comments", ifc.ADAPTER_UNKNOWN,
                "a comment on %s holds a node that cannot be read (%s)"
                % (key, exc.node_type)) from None
        return ifc.Comment(comment_id=_comment_id(row.get("id")),
                           author_id=_text(author_id),
                           at=_text(row.get("created") or row.get("updated")),
                           body=text,
                           key=intent_key_in(text))

    def read_plan(self, key):
        ticket = self.read_ticket(key)
        if not ticket.body:
            raise ifc.InterfaceRefused(INTERFACE, "read_plan", ifc.ADAPTER_UNKNOWN,
                                       "the ticket carries no plan text")
        return ifc.PlanView(locator="jira:%s/description" % key,
                            digest=ticket.plan_digest or "",
                            version=str(ticket.revision), body=ticket.body)

    def lookup_by_key(self, intent_key):
        if not _text(intent_key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key",
                                       ifc.ARGUMENT_MISSING, "no intent key")
        try:
            rows = self._transport.search(intent_key)
        except Exception as exc:
            raise _refused("lookup_by_key", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if isinstance(rows, dict):
            rows = rows.get("comments") or rows.get("results") or []
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the search answered no listing")
        carries = [row for row in rows
                   if isinstance(row, dict) and intent_key in
                   (jira_plan.body_of(row) if isinstance(row.get("body"), dict)
                    else _text(row.get("body")))]
        if not carries:
            raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        if len(carries) > 1:
            raise ifc.InterfaceRefused(
                INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "%d objects carry %s (%s): a duplicate is doubt, not a find"
                % (len(carries), intent_key,
                   ", ".join(sorted(_comment_id(row.get("id")) for row in carries))))
        row = carries[0]
        body = row.get("body")
        body = jira_plan.body_of({"body": body}) if isinstance(body, dict) \
            else _text(body)
        kind = kind_of_body(body)
        if kind is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "the object carrying %s names no kind in its first token, so "
                "what it is cannot be told" % intent_key)
        return ifc.Found(key=intent_key, remote_id=_comment_id(row.get("id")),
                         kind=kind,
                         body_hash=hashlib.sha256(body.encode("utf-8")).hexdigest())

    # -- writes ----------------------------------------------------------------
    def comment(self, key, body, intent_key):
        self._require_write_args(key, intent_key)
        if not _text(body).strip():
            raise ifc.InterfaceRefused(INTERFACE, "comment",
                                       ifc.ARGUMENT_MISSING, "no comment body")
        kind = kind_of_body(body)
        if kind != "comment":
            raise ifc.InterfaceRefused(
                INTERFACE, "comment", ifc.ARGUMENT_MISSING,
                "a comment posts its keyed note (%r), not the bare body"
                % (comment_note(key, "")))
        posted = _body_with_key(body, intent_key)
        try:
            answer = self._transport.comment(key, posted)
        except Exception as exc:
            raise ifc.InterfaceRefused(INTERFACE, "comment", ifc.ADAPTER_REFUSED,
                                       "%s: %s" % (type(exc).__name__, exc)) \
                from None
        remote_id = _comment_id((answer or {}).get("id") if isinstance(answer, dict)
                                else None)
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=hashlib.sha256(
                                posted.encode("utf-8")).hexdigest())

    def transition(self, key, state, source_id, intent_key):
        self._require_write_args(key, intent_key)
        if not _text(source_id).strip():
            raise ifc.InterfaceRefused(INTERFACE, "transition",
                                       ifc.ARGUMENT_MISSING, "no owner source")
        if state not in schema.TICKET_STATES:
            raise ifc.InterfaceRefused(
                INTERFACE, "transition", ifc.ILLEGAL_TRANSITION,
                "%r is not a ticket state %s; nothing is written"
                % (state, list(schema.TICKET_STATES)))
        note = transition_note(key, state, source_id)
        body = _body_with_key(note, intent_key)
        try:
            answer = self._transport.comment(key, body)
            self._transport.transition(key, state)
        except Exception as exc:
            raise _refused("transition", ifc.ADAPTER_REFUSED, exc, key) from None
        remote_id = _comment_id((answer or {}).get("id") if isinstance(answer, dict)
                                else None)
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=state)

    def publish_plan(self, key, plan, expected_version, intent_key):
        self._require_write_args(key, intent_key)
        ticket = self.read_ticket(key)
        if expected_version is not None and str(ticket.revision) != str(
                expected_version):
            raise ifc.InterfaceRefused(INTERFACE, "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       "the tracker is at %s" % ticket.revision)
        body = _body_with_key(plan_note(key, plan.digest or ""), intent_key)
        try:
            answer = self._transport.comment(key, body)
        except Exception as exc:
            raise _refused("publish_plan", ifc.ADAPTER_REFUSED, exc, key) from None
        remote_id = _comment_id((answer or {}).get("id") if isinstance(answer, dict)
                                else None)
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=plan.digest)

    def validate_delivery(self, key, expected):
        if not _text(key).strip() or expected is None:
            raise ifc.InterfaceRefused(INTERFACE, "validate_delivery",
                                       ifc.ARGUMENT_MISSING,
                                       "a key and a delivery are required")
        found = self.lookup_by_key(expected.key) if expected.key else None
        if found is None or (expected.remote_id
                             and found.remote_id != expected.remote_id):
            raise ifc.InterfaceRefused(INTERFACE, "validate_delivery",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the read-back is not this delivery")
        return expected

    def set_field(self, key, field, value, intent_key):
        """Write one named field and read it back; the key makes it idempotent."""
        self._require_write_args(key, intent_key)
        for name, item in (("field", field), ("value", value)):
            if not isinstance(item, str) or not item.strip():
                raise ifc.InterfaceRefused(INTERFACE, "set_field",
                                           ifc.ARGUMENT_MISSING,
                                           "no %s given" % name)
        try:
            found = self.lookup_by_key(intent_key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
            found = None
        if found is not None:
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id=found.remote_id,
                                read_back=found.body_hash)
        note = field_note(key, field, value)
        posted = _body_with_key(note, intent_key)
        try:
            answer = self._transport.set_field(key, field, value)
            self._transport.comment(key, posted)
        except Exception as exc:
            raise _refused("set_field", ifc.ADAPTER_REFUSED, exc, key) from None
        held = answer.get(field) if isinstance(answer, dict) else None
        if held is not None and held != value:
            raise ifc.InterfaceRefused(
                INTERFACE, "set_field", ifc.ADAPTER_UNKNOWN,
                "the field read back %r, not the value written, on %s"
                % (held, key))
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=_comment_id((answer or {}).get("id")
                                                  if isinstance(answer, dict)
                                                  else None),
                            read_back=value)

    def read_settings(self):
        """The tracker conditions, as the tracker states them (CFG-2, MRG-4)."""
        try:
            rows = self._transport.settings()
        except Exception as exc:
            raise _refused("read_settings", ifc.ADAPTER_UNKNOWN, exc) from None
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(INTERFACE, "read_settings",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the settings answer is not a list")
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            state = row.get("state")
            if state not in schema.SETTING_STATES:
                continue
            out.append(ifc.SettingView(name=row.get("name") or "",
                                       state=state,
                                       value=row.get("value")))
        return out

    @staticmethod
    def _require_write_args(key, intent_key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "write", ifc.ARGUMENT_MISSING,
                                       "no ticket key")
        if not _text(intent_key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "write",
                                       ifc.INTENT_KEY_REQUIRED,
                                       "a write carries bvh:<intent id> (LED-4)")


def _body_with_key(body, key):
    """The body `core/remote_writes.py` hashes: the note, then the key."""
    body = body or ""
    return body.rstrip("\n") + ("\n" if body.strip() else "") + key


def run_scene(scene):
    """One offline scene through the adapter; return what it answered."""
    saved = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = _SELFTEST_TOKEN
    try:
        transport = SceneTransport(dict(scene.get("tracker") or {}))
        adapter = JiraTrackerAdapter(transport=transport)
        case = scene.get("case") or "view"
        key = scene.get("key") or "PROJ-7"
        if case == "view":
            ticket = adapter.read_ticket(key)
            return {"case": case, "key": ticket.key, "state": ticket.state,
                    "digest": ticket.plan_digest}
        if case == "transition":
            delivery = adapter.transition(
                key, scene.get("state") or "DONE",
                scene.get("source") or "jira:comment:1001",
                scene.get("intent") or "bvh:adapter-scene")
            return {"case": case, "state": delivery.read_back,
                    "writes": sum(1 for one in transport.writes
                                  if one[0] == "transition")}
        raise ifc.InterfaceRefused(INTERFACE, "scene", ifc.ARGUMENT_MISSING,
                                   "%r is not a scene case" % (case,))
    finally:
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", required=True,
                        help="a JSON scene the offline check runs")
    args = parser.parse_args(argv)
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": type(exc).__name__}))
        return 2
    try:
        result = run_scene(scene)
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
