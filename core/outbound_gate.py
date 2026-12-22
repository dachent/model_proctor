#!/usr/bin/env python3
"""outbound_gate — the one gate every outbound write passes (STO-6, P10).

The harness writes outside its own volume in exactly four ways that matter here:
a tracker comment or transition, a plan published to a ticket, and a code-host
write (a branch, a PR, a merge, a check, an approval). Each of them is a
publication, so each goes through two checks before it leaves:

  1. **The incident gate** (STO-4). `incidents_store.require_lane` answers for
     the lane that is writing. A lane with an open incident writes nothing; a
     store that is unmigrated, unreadable, missing its tables or corrupt refuses
     and the write does not happen. `docs/steps/S2.md` carried this wiring from
     S1b, where the gate had no production caller: the gate asks the store
     *first*, so a blocked lane never reaches the scanner or the adapter.
  2. **The project's `data_policy`** (STO-6, STO-7), through the one call
     `outbound_scan.require_allowed` and the one engine behind it. With no
     policy the S1a stub refuses every write: fail-closed is the default, and a
     policy that names an unwired scan, a scanner that raises, and an answer
     that is not an explicit `allowed is True` all refuse.

Only then is the wrapped adapter called. The gate adds no policy of its own, no
second scanner and no second store: it is a proxy that gives the adapter's own
methods a check in front, so a consumer swaps `adapter` for
`gate.gated_tracker(adapter)` and nothing else changes.

Two properties the controls rest on:

  * **Nothing escapes.** Every method of `TrackerAdapter` and `CodeHost` is
    present on the proxy and the proxy has no other public method, so a caller
    holding the proxy cannot reach the adapter's write path around the gate. A
    test compares the proxy's surface with `interfaces.INTERFACE_METHODS`.
  * **The refusal carries no outbound text.** A refusal names the operation,
    the target, the code and the reason the scanner itself gave (rules and
    counts). When the scanner fails, its own message is withheld: it may quote
    the body, and the body is what may be sensitive.

Codes a caller switches on: `gate_unwired` (no store or no lane, or no adapter
to gate), `lane_blocked`, `policy_refused`.

Reads are not outbound writes and are passed through: a read publishes nothing,
and scanning one would refuse a lane its own ledger.

Stdlib only, Python 3.10.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents  # noqa: E402  (S1b's refusal types, so a caller catches one)
import incidents_store as store  # noqa: E402
import outbound_scan  # noqa: E402

WRITE = "write"

GATE_UNWIRED = "gate_unwired"
LANE_BLOCKED = "lane_blocked"
POLICY_REFUSED = "policy_refused"
CODES = (GATE_UNWIRED, LANE_BLOCKED, POLICY_REFUSED)

REDACTED = "[redacted]"


class OutboundGateRefused(PermissionError):
    """An outbound write the gate would not let out."""

    def __init__(self, op, target, code, reason, incident_ids=()):
        if code not in CODES:
            raise ValueError("%r is not a gate refusal code; add it to CODES "
                             "first" % (code,))
        self.op = str(op)
        self.target = str(target)
        self.code = code
        self.reason = reason
        self.incident_ids = tuple(incident_ids)
        super().__init__(f"outbound {self.op} to {self.target} refused "
                         f"({code}): {reason}")


def _body_text(body):
    """The outbound text as text, for redacting it out of a message."""
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body
    try:
        return json.dumps(body, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(body)


def _reason(verdict_reason, body):
    """The reason the gate passes on: never the outbound text.

    A scanner error's message may quote the body it was reading, so only the
    error's kind and type survive; any other reason names rules and counts, and
    the body is removed even from that.
    """
    reason = str(verdict_reason or "")
    head = reason.split(": ")
    if len(head) >= 2 and head[0] == outbound_scan.SCANNER_ERROR:
        return (f"{head[0]}: {head[1]}: the scanner's own message is withheld "
                f"(it may quote the outbound text)")
    text = _body_text(body)
    if text and len(text) >= 6 and text in reason:
        return reason.replace(text, REDACTED)
    return reason


class OutboundGate:
    """The two checks, and the two proxies that put them in front of an adapter."""

    def __init__(self, conn=None, lane=None, policy=None, scanner=None):
        self._conn = conn
        self._lane = lane
        self._policy = policy
        self._scanner = scanner

    def check(self, op, target, body=None):
        """Refuse the write, or return the scanner's verdict when it may go out."""
        if self._conn is None:
            raise OutboundGateRefused(
                op, target, GATE_UNWIRED,
                "no control.db connection: the incident gate cannot answer, so "
                "no outbound write is allowed")
        if not isinstance(self._lane, str) or not self._lane.strip():
            raise OutboundGateRefused(
                op, target, GATE_UNWIRED,
                "no lane named: which lanes are blocked cannot be decided, so "
                "no outbound write is allowed")
        try:
            store.require_lane(self._conn, self._lane)
        except incidents.LaneBlocked as exc:
            raise OutboundGateRefused(op, target, LANE_BLOCKED, str(exc),
                                      exc.incident_ids) from None
        except Exception as exc:  # fail closed: any other error is a refusal
            raise OutboundGateRefused(
                op, target, LANE_BLOCKED,
                f"the incident store could not be read: {type(exc).__name__}: "
                f"{exc}") from None
        try:
            return outbound_scan.require_allowed(
                op, target, body=body, policy=self._policy,
                scanner=self._scanner)
        except outbound_scan.OutboundRefused as exc:
            raise OutboundGateRefused(op, target, POLICY_REFUSED,
                                      _reason(exc.reason, body)) from None
        except Exception as exc:  # fail closed
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the outbound scan could not be run: {type(exc).__name__}") \
                from None

    def gated_tracker(self, inner):
        """A `TrackerAdapter` whose writes pass `check` before the adapter."""
        if inner is None:
            raise OutboundGateRefused(
                "bind", "tracker", GATE_UNWIRED,
                "no tracker adapter to gate; a bare adapter must not be used")
        return GatedTrackerAdapter(inner, self)

    def gated_code_host(self, inner):
        """A `CodeHost` whose writes pass `check` before the host."""
        if inner is None:
            raise OutboundGateRefused(
                "bind", "codehost", GATE_UNWIRED,
                "no code host to gate; a bare host must not be used")
        return GatedCodeHost(inner, self)


class GatedTrackerAdapter:
    """TRK-2's tracker surface; the three writes are gated, the reads are not."""

    def __init__(self, inner, gate):
        self._inner = inner
        self._gate = gate

    # --- writes: gated, in this order (incident gate, then the policy) --------
    def comment(self, key, body, intent_key):
        self._gate.check(WRITE, "tracker:%s" % key, body)
        return self._inner.comment(key, body, intent_key)

    def transition(self, key, state, source_id, intent_key):
        self._gate.check(WRITE, "tracker:%s/transition" % key,
                         {"state": state, "source_id": source_id})
        return self._inner.transition(key, state, source_id, intent_key)

    def publish_plan(self, key, plan, expected_version, intent_key):
        self._gate.check(WRITE, "tracker:%s/plan" % key,
                         {"version": getattr(plan, "version", None),
                          "digest": getattr(plan, "digest", None),
                          "body": getattr(plan, "body", None)})
        return self._inner.publish_plan(key, plan, expected_version, intent_key)

    # --- reads: published by nobody, so not an outbound write ------------------
    def read_ticket(self, key):
        return self._inner.read_ticket(key)

    def list_ready(self, query):
        return self._inner.list_ready(query)

    def lookup_by_key(self, intent_key):
        return self._inner.lookup_by_key(intent_key)

    def read_comments(self, key):
        return self._inner.read_comments(key)

    def read_plan(self, key):
        return self._inner.read_plan(key)

    def validate_delivery(self, key, expected):
        return self._inner.validate_delivery(key, expected)


class GatedCodeHost:
    """TRK-2's code-host surface; writes gated, reads passed through."""

    def __init__(self, inner, gate):
        self._inner = inner
        self._gate = gate

    # --- writes ---------------------------------------------------------------
    def create_branch(self, name, rev, intent_key):
        self._gate.check(WRITE, "codehost:%s" % name,
                         {"ref": name, "sha": rev, "intent": intent_key})
        return self._inner.create_branch(name, rev, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        self._gate.check(WRITE, "codehost:%s" % name,
                         {"ref": name, "sha": rev, "expected": expected_sha,
                          "intent": intent_key})
        return self._inner.update_branch(name, rev, expected_sha, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        self._gate.check(WRITE, "codehost:pr/%s->%s" % (head_ref, base_ref),
                         {"title": title, "body": body, "intent": intent_key})
        return self._inner.open_pr(head_ref, base_ref, title, body, intent_key)

    def merge(self, number, expected_head, expected_base, message, intent_key):
        self._gate.check(WRITE, "codehost:pr/%s/merge" % number,
                         {"message": message, "head": expected_head,
                          "base": expected_base, "intent": intent_key})
        return self._inner.merge(number, expected_head, expected_base, message,
                                 intent_key)

    def post_check(self, sha, name, state, summary, intent_key):
        self._gate.check(WRITE, "codehost:check/%s" % name,
                         {"sha": sha, "state": state, "summary": summary,
                          "intent": intent_key})
        return self._inner.post_check(sha, name, state, summary, intent_key)

    def approve(self, number, expected_head, intent_key):
        self._gate.check(WRITE, "codehost:pr/%s/approve" % number,
                         {"head": expected_head, "intent": intent_key})
        return self._inner.approve(number, expected_head, intent_key)

    def revoke_approval(self, number, intent_key):
        self._gate.check(WRITE, "codehost:pr/%s/revoke" % number,
                         {"pr": number, "intent": intent_key})
        return self._inner.revoke_approval(number, intent_key)

    # --- reads ---------------------------------------------------------------
    def read_head(self, ref):
        return self._inner.read_head(ref)

    def tree_of(self, rev):
        return self._inner.tree_of(rev)

    def read_blob(self, rev, path):
        return self._inner.read_blob(rev, path)

    def compare(self, base_ref, head_ref):
        return self._inner.compare(base_ref, head_ref)

    def pr_state(self, number):
        return self._inner.pr_state(number)

    def lookup_by_key(self, intent_key):
        return self._inner.lookup_by_key(intent_key)

    def list_prs(self, base_ref):
        return self._inner.list_prs(base_ref)

    def read_pr_comments(self, number):
        return self._inner.read_pr_comments(number)

    def required_checks(self, ref):
        return self._inner.required_checks(ref)

    def runs_for_commit(self, repo, sha):
        return self._inner.runs_for_commit(repo, sha)

    def read_run(self, run_id):
        return self._inner.read_run(run_id)

    def validate_delivery(self, repo, number, expected):
        return self._inner.validate_delivery(repo, number, expected)
