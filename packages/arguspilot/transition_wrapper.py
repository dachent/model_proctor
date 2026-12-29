"""The terminal transition wrapper: one write per call, settled by a read.

The cell's transition wrapper (plan 4.3 S6), on the frozen `TrackerAdapter` and
on `core/remote_writes.py`'s LED-4 state machine. Four rules, and what holds each:

1. **Exactly one terminal transition per call.** `transition()` makes one
   `RemoteWriter.send` call, `send` claims one attempt, and the attempt is the
   only place the adapter is entered. A second call with the same intent key
   reads the stored row: a confirmed write answers from the store and writes
   nothing (`sent` is False), so one intent is one transition.
2. **A lost reply is never a second write.** After the adapter is entered, `send`
   never raises; it settles by one lookup of the key. Found and equal is
   `CONFIRMED`; not found twice after the settle window is `NOT_FOUND`, which
   admits a repeat under the same key; anything else is `OUTCOME_UNKNOWN` and
   this wrapper reports `IN_DOUBT` with no write. A caller that lost the reply
   calls again with the same intent key and is settled by the lookup.
3. **Only a tracker comment of the owner is an approval.** The source is checked
   by the register's one rule (`grant_register.canonical_source`, AUT-2): a
   transcript, a prompt or a captured message is refused with
   `transcript_is_not_an_approval` and authorises nothing. The comment the source
   names is then read from the ticket, and its author must be the owner's account
   id -- otherwise `source_not_owner`. A comment that is not on the ticket is
   `source_not_found`. A captured message (`owner_input`'s row) travels beside
   the approval as `evidence`, with its attribution, and is never the approval,
   whatever that attribution says.
4. **The read-back names the state it saw.** After a confirmed write the ticket
   is read again; the outcome carries `observed`. A tracker that kept its old
   state is `NOT_CONFIRMED` with `read_back_mismatch`: a returned call is not a
   transition.

The wrapper writes the ticket, not the ledger: the ticket's state event belongs
to the closure wrapper (P06). It also does not decide who may close: a grant, a
closure record or a verdict is P05/P06's, and this module neither reads nor
re-implements them.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, os.pardir, os.pardir, "core")
for _path in (_HERE, os.path.abspath(_CORE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import owner_lines  # noqa: E402
import remote_writes  # noqa: E402
import selftest_gate  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "TransitionWrapper"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-owner-source", "ctl-s6-source-author",
            "ctl-s6-source-present", "ctl-s6-read-back-mismatch")

SOURCE_NOT_FOUND = "source_not_found"
SOURCE_NOT_OWNER = "source_not_owner"
NOT_AN_OWNER_ACT = "not_an_owner_act"
ACT_ALREADY_USED = "act_already_used"
OWNER_SPOKE_AGAIN = "owner_spoke_again"
READ_BACK_MISMATCH = "read_back_mismatch"
REFUSALS = set(ifc.CODES) | {SOURCE_NOT_FOUND, SOURCE_NOT_OWNER, NOT_AN_OWNER_ACT,
                             READ_BACK_MISMATCH, ACT_ALREADY_USED,
                             OWNER_SPOKE_AGAIN}
CONFIRMED = "CONFIRMED"
IN_DOUBT = "IN_DOUBT"
NOT_CONFIRMED = "NOT_CONFIRMED"


class WrapperRefused(RuntimeError):
    """A named refusal: a code a consumer switches on, the call, the detail."""

    def __init__(self, call, code, detail=None):
        if code not in REFUSALS:
            raise ValueError("%r is not a documented refusal code" % (code,))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s"
                         % (INTERFACE, call, code,
                            (": " + detail) if detail else ""))


@dataclass(frozen=True)
class Outcome:
    """What one call did: the state it read, the approval it used, the evidence."""

    key: str
    requested: str
    state: str
    observed: object = None
    code: object = None
    sent: bool = False
    intent_key: object = None
    remote_id: object = None
    source_id: object = None
    author_id: object = None
    evidence: object = None
    why: str = ""

    @property
    def confirmed(self):
        return self.state == CONFIRMED


def _text(call, name, value, required=False):
    if value is None:
        if required:
            raise WrapperRefused(call, ifc.ARGUMENT_MISSING,
                                 "%s is required" % name)
        return None
    if type(value) is not str:
        raise WrapperRefused(call, ifc.ARGUMENT_MISSING,
                             "%s must be a string, not %s"
                             % (name, type(value).__name__))
    if required and not value.strip():
        raise WrapperRefused(call, ifc.ARGUMENT_MISSING,
                             "no %s given" % name)
    return value


def _intent_in(body):
    """The intent key a posted body carries on its last line, or "another write"."""
    for line in reversed((body or "").splitlines()):
        line = line.strip()
        if line.startswith("bvh:"):
            return line
    return "another write"


def _later(one, other):
    """Is comment id `one` later than `other`? Numbers when both are numbers."""
    try:
        return int(one) > int(other)
    except (TypeError, ValueError):
        return str(one) > str(other)


def _capture(value):
    """The evidence beside an approval: one owner-input row, never the approval."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WrapperRefused("transition", ifc.ARGUMENT_MISSING,
                             "evidence is one owner-input record")
    message_id = value.get("message_id")
    attribution = value.get("attribution")
    if type(message_id) is not str or not message_id.strip():
        raise WrapperRefused("transition", ifc.ARGUMENT_MISSING,
                             "evidence carries its message id")
    if attribution not in schema.ATTRIBUTIONS:
        raise WrapperRefused(
            "transition", ifc.ARGUMENT_MISSING,
            "evidence carries an attribution %s" % list(schema.ATTRIBUTIONS))
    return {"message_id": message_id, "attribution": attribution}


def _mismatch(collection, out, delivery):
    """The Outcome for a write whose adapter read back another state, or None.

    One returned call is not a transition, and a tracker that says its own
    read-back did not land is a fact to report (`NOT_CONFIRMED`,
    `read_back_mismatch`), not doubt to wait out. Whether a repeat may be sent
    stays the writer's decision (settle window, two lookups).
    """
    if out.intent.state == "CONFIRMED" or delivery is None \
            or getattr(delivery, "state", None) != "mismatch":
        return None
    return Outcome(
        key=collection["key"], requested=collection["state"],
        state=NOT_CONFIRMED, observed=getattr(delivery, "read_back", None),
        code=READ_BACK_MISMATCH, sent=out.sent, intent_key=out.intent.key,
        remote_id=(out.result.remote_id if out.result else None),
        source_id=collection["source"], author_id=collection["author_id"],
        evidence=collection["evidence"],
        why="the adapter read back %r: %s; %s"
            % (getattr(delivery, "read_back", None),
               getattr(delivery, "mismatch", "") or "not landed", out.why))


class TransitionWrapper:
    """One terminal transition per call, on a keyed write and an owner comment."""

    def __init__(self, writer, adapter, *, owner_account, register):
        if not hasattr(register, "connection"):
            raise TypeError("the wrapper needs the ruling register: the owner "
                            "channel is the register's one rule (AUT-2)")
        if not isinstance(owner_account, str) or not owner_account.strip():
            raise WrapperRefused("start", ifc.ARGUMENT_MISSING,
                                 "the owner's account id is required")
        self._writer = writer
        self._adapter = adapter
        self._owner_account = owner_account
        self._register = register

    def transition(self, key, state, *, source_id, intent_key,
                   ticket_key=None, evidence=None, record_hash=None):
        """Write one terminal transition, authorised by one owner's DONE line.

        `intent_key` is required: a lost reply is settled by looking the key up,
        so a write without one could be repeated (LED-4). `record_hash` is the
        closure record's hash when the caller has one; the owner's line must carry
        it, so one line serves one close.
        """
        key = _text("transition", "key", key, required=True)
        state = _text("transition", "state", state, required=True)
        source_id = _text("transition", "source_id", source_id, required=True)
        intent_key = _text("transition", "intent_key", intent_key, required=True)
        capture = _capture(evidence)
        if not intent_key.startswith("bvh:"):
            raise WrapperRefused("transition", ifc.INTENT_KEY_REQUIRED,
                                 "the intent key is bvh:<intent id> (LED-4)")
        if state not in schema.TICKET_STATES:
            raise WrapperRefused("transition", ifc.ILLEGAL_TRANSITION,
                                 "%r is not a ticket state %s; nothing is written"
                                 % (state, list(schema.TICKET_STATES)))
        source, comment = self._approval(key, source_id, record_hash)
        self._one_use(key, source, intent_key)
        note = jira_adapter.transition_note(key, state, source)
        collection = {"key": key, "state": state, "source": source,
                      "author_id": comment.author_id, "evidence": capture}

        made = {}

        def call(gated, intent):
            # the Delivery is kept: a tracker that says its read-back did not
            # land has told us the write is not done, and that is a refusal to
            # report, not a doubt to wait out (the writer alone decides whether
            # a repeat may be sent: settle window, two lookups)
            delivery = gated.transition(key, state, source, intent)
            made["delivery"] = delivery
            return delivery

        def send():
            # r28: the adapter moves whenever the ticket reads another state, so
            # the writer's own state rule (the state it stood on, the one meant)
            # is what tells a landed move from a fresh one -- and the history
            # answers "moved on" when a person took it back since.
            return self._writer.send(
                self._adapter, call, kind="status_write", target=key, body=note,
                key=intent_key, ticket_key=ticket_key or key, state=state)

        try:
            out = send()
        except remote_writes.RemoteWriteRefused as exc:
            # r29: the state it stood on moved (a person into a column of their
            # own) -- nothing is sent, and the caller hears the reason as an
            # outcome, not as a crash. If an earlier attempt of this same key is
            # not settled, the ACT is still in doubt: no doubt disappears
            # because a later send was refused (E2E-A r43).
            earlier = ""
            settled_words = ""
            unreadable = ""
            try:
                row = self._writer.intent_by_key(intent_key)
            except Exception as row_exc:        # noqa: BLE001 - named below
                row = None
                unreadable = "%s: %s" % (type(row_exc).__name__, row_exc)
            if row is None and unreadable:
                # an unreadable row is doubt, never a clean answer (r44 1)
                earlier = (" -- the earlier attempt of this key cannot be read "
                           "(%s): whether it is settled is unknown" % unreadable)
            elif row is not None and row.state in remote_writes.OPEN_STATES:
                earlier = (" -- the earlier attempt of this key stands in doubt "
                           "(%s): nothing of it is confirmed" % (row.state,))
            elif row is not None:
                # a settled row (CONFIRMED or ABANDONED) keeps its own words
                # (r44 2): it is not doubt, and its end is not this call's
                current = self._writer.result(row.intent_id)
                settled_words = " -- the earlier attempt ended settled (%s%s)" % (
                    row.state, (": %s" % (getattr(current, "read_back", "")
                                          or getattr(current, "outcome", ""))
                                if current is not None else ""))
            return Outcome(key=key, requested=state,
                           state=IN_DOUBT if earlier else NOT_CONFIRMED,
                           code=exc.code, sent=False, intent_key=intent_key,
                           source_id=source, author_id=comment.author_id,
                           evidence=capture,
                           why="nothing was sent: %s%s%s"
                               % (exc.detail or exc.code, earlier,
                                  settled_words))
        intent = out.intent
        mismatch = _mismatch(collection, out, made.get("delivery"))
        if mismatch is not None:
            return mismatch
        if intent.state in ("WRITTEN", "NOT_FOUND"):
            # a settle that ended NOT_FOUND leaves the attempt where it stands
            # and the writer's own rule says the key may be written again: the
            # same attempt is sent once more, under the same key, and the store
            # makes a retry of it one object (P06's close does this too; here
            # it is the wrapper's own, so a caller gets one answer)
            out = send()
            intent = out.intent
            mismatch = _mismatch(collection, out, made.get("delivery"))
            if mismatch is not None:
                return mismatch
        if intent.state != "CONFIRMED":
            return Outcome(key=key, requested=state, state=IN_DOUBT,
                           sent=out.sent, intent_key=intent.key,
                           remote_id=(out.result.remote_id if out.result else None),
                           source_id=source, author_id=comment.author_id,
                           evidence=capture, why=out.why)
        if str(getattr(out.result, "outcome", "")) == "REFUSED":
            # O47 (2): settled and NOT ours (another account moved the ticket):
            # the row ends the intent, and this call did not make the move
            return Outcome(key=key, requested=state, state=NOT_CONFIRMED,
                           observed=getattr(out.result, "read_back", None),
                           sent=out.sent, intent_key=intent.key,
                           remote_id=(out.result.remote_id if out.result else None),
                           source_id=source, author_id=comment.author_id,
                           evidence=capture, why=out.why)
        try:
            observed = self._adapter.read_ticket(key).state
        except ifc.InterfaceRefused as exc:
            return Outcome(key=key, requested=state, state=IN_DOUBT,
                           observed=None, sent=out.sent, intent_key=intent.key,
                           remote_id=(out.result.remote_id if out.result else None),
                           source_id=source, author_id=comment.author_id,
                           evidence=capture,
                           why="the write is confirmed; the read-back failed "
                               "(%s): the state it saw is not known" % exc.code)
        reader = getattr(self._adapter, "platform_word", None)
        word = str(reader(state)) if callable(reader) else state
        if observed != word:
            return Outcome(key=key, requested=state, state=NOT_CONFIRMED,
                           observed=observed, code=READ_BACK_MISMATCH,
                           sent=out.sent, intent_key=intent.key,
                           remote_id=(out.result.remote_id if out.result else None),
                           source_id=source, author_id=comment.author_id,
                           evidence=capture,
                           why="the read-back names %r, not %r"
                               % (observed, state))
        return Outcome(key=key, requested=state, state=CONFIRMED,
                       observed=observed, sent=out.sent, intent_key=intent.key,
                       remote_id=(out.result.remote_id if out.result else None),
                       source_id=source, author_id=comment.author_id,
                       evidence=capture, why=out.why)

    def _one_use(self, key, source, intent_key):
        """One owner act, one intent: the source on the ticket names its own write."""
        for other in self._adapter.read_comments(key):
            body = other.body or ""
            if source not in body or intent_key in body:
                continue
            if other.comment_id == source.rsplit(":", 1)[-1]:
                continue
            raise WrapperRefused(
                "transition", ACT_ALREADY_USED,
                "%s was already used by the write %s on %s: one act is one use"
                % (source, _intent_in(body), key))

    def _approval(self, key, source_id, record_hash=None):
        """The owner's DONE line for this ticket and this record, or a refusal."""
        try:
            source = grant_register.canonical_source(
                self._register.connection(), "owner_comment", source_id,
                call="transition")
        except ifc.InterfaceRefused as exc:
            raise WrapperRefused("transition", exc.code, exc.detail) from None
        comments = self._adapter.read_comments(key)
        if not isinstance(comments, list) or any(
                not isinstance(one, ifc.Comment) for one in comments):
            raise WrapperRefused(
                "transition", ifc.ADAPTER_UNKNOWN,
                "the ticket's comments are not a comment listing, so the "
                "approval cannot be read")
        comment_id = source.rsplit(":", 1)[-1]
        matches = [one for one in comments if one.comment_id == comment_id]
        if not matches:
            raise WrapperRefused(
                "transition", SOURCE_NOT_FOUND,
                "%s is not on %s: the approval is the comment, and this ticket "
                "does not carry it" % (source, key))
        comment = matches[0]
        if comment.author_id != self._owner_account:
            raise WrapperRefused(
                "transition", SOURCE_NOT_OWNER,
                "%s was written by %r, not by the owner account"
                % (source, comment.author_id))
        acts = owner_lines.acts_in(comment, author_id=self._owner_account)
        # the same DONE line again is the same yes (READ7-C F1): a later owner
        # comment that is itself this record's line does not stop the close; any
        # other later word does
        def _same_yes(one):
            if record_hash is None:
                return False
            again = owner_lines.acts_in(one, author_id=self._owner_account)
            return owner_lines.done_for(list(again), key, record_hash) is not None
        later = [one for one in comments
                 if one.author_id == self._owner_account
                 and _later(one.comment_id, comment.comment_id)
                 and one.comment_id != comment.comment_id
                 and not _same_yes(one)]
        if later:
            raise WrapperRefused(
                "transition", OWNER_SPOKE_AGAIN,
                "the owner wrote again on %s after %s (%s): the newest word is read, "
                "and this one is not the act"
                % (key, source, later[-1].comment_id))
        if owner_lines.done_for(acts, key, record_hash) is None:
            raise WrapperRefused(
                "transition", NOT_AN_OWNER_ACT,
                "%s carries no DONE line for %s%s: the owner's word is a whole "
                "line, and a question, a quote or a no is evidence only"
                % (source, key,
                   (" with record %s" % record_hash[:8]) if record_hash else ""))
        return source, comment


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): an offline scene, its own store, no live call.
# ---------------------------------------------------------------------------

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s6/p01-scene"
REPO = "example/repo"


def _scene_project(root, scene):
    """A control.db, the register, the gate and the writer, all under `root`."""
    path = Path(root) / "control.db"
    conn = schema.open_control(path, create=True)
    schema.set_incidents_source(conn, "control.db")
    conn.commit()
    gate = outbound_gate.OutboundGate(conn=conn, lane=LANE, policy=POLICY)
    tracker = jira_adapter.SceneTransport(dict(scene.get("tracker") or {}))
    adapter = gate.gated_tracker(jira_adapter.JiraTrackerAdapter(transport=tracker))
    leases = leases_module.LeaseStore(path, clock=lambda: remote_writes._iso(
        time.time()))
    writer = remote_writes.RemoteWriter(
        path, lane=LANE, policy=POLICY, repo=REPO, settle_seconds=30,
        sleep=lambda _seconds: None, lease_store=leases)
    return conn, writer, adapter, tracker


def run_scene(scene):
    """Run one scene through the shipped wrapper; return what it did.

    The scene enables this package's own selftest token for the injected
    transport and puts the environment back, so a caller's process is unchanged.
    """
    saved = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
    scratch = tempfile.mkdtemp(prefix="bvh-s6-p01-scene-")
    conn = writer = None
    try:
        conn, writer, adapter, tracker = _scene_project(scratch, scene)
        wrapper = TransitionWrapper(
            writer, adapter,
            owner_account=scene.get("owner_account") or "owner-account-1",
            register=grant_register.AuthorityRegister(
                ledger_module.Ledger(conn=conn)))
        intent = scene.get("intent")
        calls = int(scene.get("calls") or 1)
        outcomes = []
        for _index in range(calls):
            outcomes.append(wrapper.transition(
                scene.get("key") or "PROJ-7", scene.get("state") or "DONE",
                source_id=scene.get("source") or "",
                intent_key=intent, evidence=scene.get("evidence"),
                record_hash=scene.get("record_hash")))
        last = outcomes[-1]
        return {"state": last.state, "code": last.code,
                "observed": last.observed, "why": last.why,
                "sent": last.sent,
                "writes": sum(1 for one in tracker.writes
                              if one[0] == "transition"),
                "calls": len(tracker.writes),
                "outcomes": [outcome.state for outcome in outcomes]}
    finally:
        for handle in (writer, conn):
            try:
                handle.close()
            except Exception:
                pass
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", required=True,
                        help="a JSON scene the offline check runs")
    args = parser.parse_args(argv)
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        result = run_scene(scene)
    except WrapperRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    except Exception as exc:  # a wrong shape is one refusal, never a traceback
        print(json.dumps({"code": "scene_refused",
                          "detail": type(exc).__name__}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("state") == CONFIRMED else 1


if __name__ == "__main__":
    sys.exit(main())
