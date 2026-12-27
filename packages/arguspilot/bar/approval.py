"""The governor's approval: look first, write once, re-read, revoke on a move.

Two calls, never one (the lead's ruling 3): `evaluator.evaluate` decides over a
read, and this module acts on that verdict. The act is:

  1. no verdict, no write;
  2. look the intent key up at the host before anything is sent — a lost reply is
     settled by that look, and a look that fails is `unknown` and sends nothing;
  3. one write through `remote_writes.RemoteWriter` (the repo's one remote-write
     state machine: one lease, one attempt, one lookup, one row) — there is no
     second writer here;
  4. re-read the head, and revoke when it is not the head that was evaluated.

The bar's reason is recorded beside the host's answer, never inside it: a row of
`outcome.jsonl` holds `reasons` (why the bar refused, or that it approved) and
`host` (what the host says the PR is), and the suite asserts on the two apart, so
a bar that refuses everything cannot pass by making the host agree.
"""
import hashlib
import json
import os
import re
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Approval"
KEY_PREFIX = "bvh:bar-approve"
OUTCOME_NAME = "outcome.jsonl"
STATES = ("approved", "already", "revoked", "refused", "unknown",
          "head_moved", "revoke_failed")
#: The two states one approval has, as the fact's own word for each.
APPROVED = "approved"
WITHDRAWN = "withdrawn"
#: The one key grammar: what this module mints and what the hosts parse
#: (`hosts.parse_key` is this shape, never a second regex of its own).
KEY_SHAPE = re.compile(
    r"^bvh:bar-approve(?P<withdrawn>-revoke)?:(?P<number>\d+)"
    r":(?P<head>[0-9a-f]{40})(?::(?P<occasion>\d+))?$")


class Key(NamedTuple):
    """What a bar key names: the PR, the head, the state, the act's occasion."""

    number: int
    head: str
    state: str
    occasion: int = 1


def parse_key(key):
    """The act a bar key names, or `None` when it is not one of ours.

    One grammar for the mint (`key_for`, `revoke_key_for`, `_occasion_key`) and
    the read (`hosts.py`): a key the hosts cannot parse is an object they cannot
    find, whatever the platform holds.
    """
    hit = KEY_SHAPE.match(str(key or ""))
    if hit is None:
        return None
    return Key(int(hit.group("number")), hit.group("head"),
               WITHDRAWN if hit.group("withdrawn") else APPROVED,
               int(hit.group("occasion") or 1))


def head_of(head):
    """The head a key and a fact carry: a full sha, at most 40 characters."""
    text = str(head or "").strip()
    if not text:
        raise refusal.BarRefused("head_of", ifc.ARGUMENT_MISSING,
                                 "an approval needs the head it is given at")
    return text[:40]


def fact(number, head, state):
    """The one text an approval or its withdrawal states (r16).

    The write's body is this text and its content hash is the intent's hash; the
    host rebuilds the **same** text from what the platform shows in its own read
    -- the number asked, the sha the object stands on, the state it reads there
    -- and hashes that. Neither side copies the other's text or its hash, and a
    state nobody read is never stated.
    """
    if state not in (APPROVED, WITHDRAWN):
        raise refusal.BarRefused("fact", ifc.ARGUMENT_MISSING, str(state))
    return "pull request %d at head %s: %s" % (int(number), head_of(head), state)


def fact_hash(number, head, state):
    """The content hash of that one text (`remote_writes.body_hash`, same digest)."""
    return hashlib.sha256(fact(number, head, state).encode("utf-8")).hexdigest()


class Attempt(NamedTuple):
    """What was done, why, and what the host said; the two are kept apart."""

    state: str
    key: str = ""
    head: str = ""
    reasons: tuple = ()
    host: dict = None
    wrote: bool = False
    delivery: object = None

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"state": self.state, "key": self.key, "head": self.head,
                "wrote": self.wrote,
                "reasons": [one.as_dict() for one in self.reasons],
                "host": dict(self.host or {})}


def key_for(number, head):
    """One intent key per PR and head: two approvals of one head are one write."""
    return "%s:%s:%s" % (KEY_PREFIX, int(number), head_of(head))


def host_says(read):
    pr = getattr(read, "pr", None)
    if pr is None:
        return {}
    return {"state": pr.state, "head_sha": pr.head_sha, "base_sha": pr.base_sha,
            "approvals": list(pr.approvals or ()), "mergeable": pr.mergeable}


def record(path, attempt):
    """One line beside the host's answer; a line the suite can count."""
    if not path:
        return attempt
    folder = os.path.dirname(os.path.abspath(str(path)))
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(attempt.as_dict(), sort_keys=True) + "\n")
    return attempt


def _reread(host, number):
    """The PR as the host states it now; an unreadable answer is `None`."""
    try:
        return host.pr_state(int(number))
    except Exception:                              # noqa: BLE001 - unknown
        return None


def _after_view(view, read):
    """The host's answer after the act, in the shape `host_says` records."""
    if view is None:
        return host_says(read)
    return {"state": view.state, "head_sha": view.head_sha,
            "base_sha": view.base_sha, "approvals": list(view.approvals or ()),
            "mergeable": view.mergeable}


def _revoke(host, number, key):
    """`(delivery, why)`: a revoke that did not answer is its own state, retried."""
    try:
        return host.revoke_approval(int(number), key), ""
    except Exception as exc:                       # noqa: BLE001 - one refusal
        return None, getattr(exc, "code", None) or type(exc).__name__


def _seen(view, account):
    """Is the governor's approval in the re-read? `None` when it cannot be told."""
    if view is None:
        return None
    approvals = tuple(str(one) for one in getattr(view, "approvals", ()) or ())
    if not account:
        return bool(approvals) or None
    return account in approvals


def approve_one(host, read, verdict, *, writer=None, outcome_path=None,
                settle=None, account=None):
    """The whole act, in the order the rules fix; nothing is written on doubt."""
    cfg_account = account if isinstance(account, str) else ""
    if read is None or getattr(read, "pr", None) is None:
        return record(outcome_path, Attempt(
            "refused", reasons=(refusal.make("adapter_unknown", "the PR",
                                             "no read to approve from"),)))
    pr = read.pr
    head = pr.head_sha
    base = key_for(pr.number, head)
    try:
        key = _occasion_key(writer, base, revoke_key_for(pr.number, head))
    except refusal.BarRefused as exc:
        return record(outcome_path, Attempt(
            "refused", base, head,
            (refusal.make(exc.code, pr.number, exc.detail),), host_says(read)))
    if verdict is None or not getattr(verdict, "approved", False):
        reasons = tuple(getattr(verdict, "reasons", ()) or ()) or (
            refusal.make("approval_refused", "PR %s" % pr.number,
                         "no approved verdict was given"),)
        return record(outcome_path, Attempt("refused", key, head, reasons,
                                            host_says(read)))
    try:
        superseded = _earlier_withdrawal(writer, key)
    except refusal.BarRefused as exc:
        return record(outcome_path, Attempt(
            "refused", key, head,
            (refusal.make(exc.code, pr.number, exc.detail),), host_says(read)))
    if superseded is not None:
        return record(outcome_path, Attempt(
            "refused", key, head,
            (refusal.make("approval_superseded", pr.number,
                          "the ledger holds the withdrawal at occasion %d, "
                          "newer than this approval's %d: nothing is sent"
                          % (superseded.occasion, parse_key(key).occasion)),),
            host_says(read)))

    found = None
    try:
        found = host.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.KEY_LOOKUP_MISSING:
            return record(outcome_path, Attempt(
                "unknown", key, head,
                (refusal.make("adapter_unknown", key,
                              "the look-up failed (%s); nothing was written"
                              % exc.code),), host_says(read)))
    if found is not None:
        if str(getattr(found, "kind", "")) not in ("approval", ""):
            return record(outcome_path, Attempt(
                "unknown", key, head,
                (refusal.make("adapter_unknown", key,
                              "the key is held by a %r, not an approval; "
                              "nothing was written"
                              % getattr(found, "kind", "")),), host_says(read)))
        view = _reread(host, pr.number)
        if view is None:
            return record(outcome_path, Attempt(
                "unknown", key, head,
                (refusal.make("approval_unread", pr.number,
                              "the look-up found the key and the re-read did not "
                              "answer: nothing is claimed until it does"),),
                host_says(read), False, found))
        if view.head_sha != head:
            delivery, why = _revoke(host, pr.number, key)
            reason = refusal.make("push_in_window", pr.number,
                                  "the head is %s, the approved head was %s"
                                  % (view.head_sha[:12], head[:12]))
            if delivery is None:
                return record(outcome_path, Attempt(
                    "revoke_failed", key, head,
                    (reason, refusal.make("revoke_failed", pr.number,
                                          "the revoke did not answer (%s)"
                                          % why)), _after_view(view, read),
                    False, None))
            return record(outcome_path, Attempt(
                "revoked", key, head, (reason,), _after_view(view, read),
                False, delivery))
        return record(outcome_path, Attempt("already", key, head, (),
                                            _after_view(view, read), False,
                                            found))

    if writer is None:
        return record(outcome_path, Attempt(
            "refused", key, head,
            (refusal.make("approval_refused", pr.number,
                          "no remote writer was given: the governor writes "
                          "through RemoteWriter and nothing else"),),
            host_says(read)))

    def call(gated, intent_key):
        return gated.approve(int(pr.number), head, intent_key)

    try:
        delivery = writer.send(host, call, kind="approval",
                               target=str(pr.number),
                               body=fact(pr.number, head, APPROVED), key=key,
                               ttl_seconds=settle or 60)
    except Exception as exc:                       # noqa: BLE001 - one refusal
        code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
        return record(outcome_path, Attempt(
            "unknown", key, head,
            (refusal.make("approval_refused", pr.number,
                          "the writer refused before the host was entered "
                          "(%s: %s)" % (code, str(exc)[:300])),),
            host_says(read)))

    result = getattr(delivery, "result", None)
    state = str(getattr(result, "outcome", "") or "").upper()
    if state not in ("LANDED", "CONFIRMED", "read_back"):
        reasons = [refusal.make("approval_refused", pr.number,
                                "the write ended %r" % (state.lower(),))]
        if state in ("OUTCOME_UNKNOWN", "DOUBT", "UNKNOWN"):
            reasons = [refusal.make("adapter_unknown", key,
                                    "the write's outcome is %r: it is neither "
                                    "an approval nor a safe retry"
                                    % (state.lower(),))]
        return record(outcome_path, Attempt("unknown", key, head,
                                            tuple(reasons), host_says(read),
                                            True, delivery))

    view = _reread(host, pr.number)
    if view is None:
        return record(outcome_path, Attempt(
            "unknown", key, head,
            (refusal.make("approval_unread", pr.number,
                          "the re-read after the write did not answer: the "
                          "approval is looked at again on the next tick"),),
            host_says(read), True, delivery))
    if view.head_sha != head:
        withdrawn, why = _revoke(host, pr.number, key)
        if withdrawn is None:
            return record(outcome_path, Attempt(
                "revoke_failed", key, head,
                (refusal.make("push_in_window", pr.number,
                              "the head moved to %s between the approval and "
                              "the re-read" % view.head_sha[:12]),
                 refusal.make("revoke_failed", pr.number,
                              "the revoke did not answer (%s): it is retried "
                              "and paged" % why)),
                _after_view(view, read), True, None))
        return record(outcome_path, Attempt(
            "revoked", key, head,
            (refusal.make("push_in_window", pr.number,
                          "the head moved to %s between the approval and the "
                          "re-read" % view.head_sha[:12]),),
            _after_view(view, read), True, withdrawn))
    account = (cfg_account or "")
    if _seen(view, account) is False:
        return record(outcome_path, Attempt(
            "unknown", key, head,
            (refusal.make("approval_unread", pr.number,
                          "the approval is not in the re-read: nothing is "
                          "claimed, and it is looked at again"),),
            _after_view(view, read), True, delivery))
    return record(outcome_path, Attempt("approved", key, head, (),
                                        _after_view(view, read), True,
                                        delivery))


def revoke_key_for(number, head):
    """One intent key per PR and head for the **withdrawal** (LED-4).

    Not the approval's key: a revoke recorded under it would settle as the
    approval it removes. The host posts its withdrawal under this key, so the
    key's own look-up is what settles a lost reply.
    """
    return "%s-revoke:%s:%s" % (KEY_PREFIX, int(number), head_of(head))


#: What the hosts post as the withdrawal's own text (GitHub's check summary,
#: Bitbucket's status description): it carries the intent key, which is what a
#: look-up on GitHub matches. The intent's **content** is `fact(..., WITHDRAWN)`.
REVOKE_BODY = "the bar withdrew its verdict %s"


def _earlier_withdrawal(writer, key):
    """The withdrawal the ledger holds that is **newer** than this approval.

    The occasion counts the opposite acts before an act (A1, W2, A3 ...), so a
    withdrawal at a later occasion means the bar has already taken this verdict
    away. Sending the approval again would put back what the bar withdrew -- and
    on a host whose withdrawal is an *absence*, it would post a new object for a
    verdict that no longer stands (r17). A store that cannot be read refuses the
    act by name, as `_occasion_key` does.
    """
    bar = parse_key(key)
    listing = getattr(writer, "intents", None) if writer is not None else None
    if bar is None or bar.state != APPROVED or not callable(listing):
        return None
    try:
        rows = list(listing())
    except Exception as exc:                       # noqa: BLE001 - a read, refused
        raise refusal.BarRefused(
            "occasion", "intent_unread",
            "the intent store could not be read (%s: %s)"
            % (getattr(exc, "code", None) or type(exc).__name__,
               str(exc)[:200])) from None
    for one in rows:
        other = parse_key(getattr(one, "key", ""))
        if other is None or other.state != WITHDRAWN:
            continue
        if other.number == bar.number and other.head == bar.head \
                and other.occasion > bar.occasion:
            return other
    return None


def _settle_open_approvals(writer, host, number, head):
    """Settle the approvals of this PR and head that a kill left open -- now.

    A withdrawal removes the approval the platform shows, and afterwards the open
    row can only end `NOT_FOUND` ("may be written again") for a write that did
    land: a retry of it would post the approval the bar has just withdrawn (r17).
    So it is settled **before** the withdrawal is sent. A read that fails -- the
    store's own listing of the open rows included -- is no reason to withhold the
    withdrawal: it is the safe side, and the writer's own result stands as it is.
    """
    pending = getattr(writer, "pending", None) if writer is not None else None
    reconcile = getattr(writer, "reconcile", None) if writer is not None else None
    if not callable(pending) or not callable(reconcile):
        return ()
    try:
        here = head_of(head)
        keys = []
        for one in pending():
            bar = parse_key(getattr(one, "key", ""))
            if bar is None or bar.state != APPROVED:
                continue
            if bar.number == int(number) and bar.head == here:
                keys.append(one.key)
        if not keys:
            return ()
        return tuple(reconcile(host, keys=keys) or ())
    except Exception:                              # noqa: BLE001 - the safe side
        return ()


def _occasion_key(writer, base, opposite):
    """The key of **this act** at one PR and head: `base:<occasion>`.

    One key is one act, and the two acts at a head are the approval and its
    withdrawal. The approval's occasion is 1 + the withdrawals the store has
    confirmed at that head, the withdrawal's is 1 + the approvals; so a repeat of
    the same act (the same occasion) reuses its key -- the writer answers a
    CONFIRMED key with the stored result and sends nothing, and an unsettled one
    is settled by the key's look-up -- while an act after the opposite one is a
    new key, sent exactly once. Nothing frozen: the row's own key carries it.

    A scene with no store (`writer=None` or a stand-in without a connection)
    keeps the bare base; it has no rows to count and no store to lie to.
    """
    listing = getattr(writer, "intents", None) if writer is not None else None
    if not callable(listing):
        return base
    try:
        confirmed = [one for one in listing("CONFIRMED")
                     if str(getattr(one, "key", "")) == opposite
                     or str(getattr(one, "key", "")).startswith(opposite + ":")]
    except Exception as exc:                       # noqa: BLE001 - a read, refused
        # A store that cannot say which act this is refuses the act by name:
        # guessing the base key would send the act as an earlier one's repeat.
        raise refusal.BarRefused(
            "occasion", "intent_unread",
            "the intent store could not be read (%s: %s)"
            % (getattr(exc, "code", None) or type(exc).__name__,
               str(exc)[:200])) from None
    return "%s:%d" % (base, len(confirmed) + 1)


def revoke(host, number, head, *, reason, writer=None, settle=None):
    """Withdraw the governor's approval at a head, through the one writer.

    LED-4: the revoke is a remote write like the others. It carries its own
    intent key (`revoke_key_for`), the row is written **before** the call, and a
    reply lost to a kill is settled by the look-up of that key on the next tick
    (`RemoteWriter.settle`), never guessed. Without a writer (a scene with no
    store) the call is the host's own and no row is claimed.
    """
    base = revoke_key_for(number, head)
    try:
        key = _occasion_key(writer, base, key_for(number, head))
    except refusal.BarRefused as exc:
        return Attempt("revoke_failed", base, head,
                       (reason, refusal.make(exc.code, number, exc.detail)))
    if writer is None:
        delivery, why = _revoke(host, number, key)
        if delivery is None:
            return Attempt("revoke_failed", key, head,
                           (reason, refusal.make("revoke_failed", number,
                                                 "the revoke did not answer (%s): "
                                                 "it is retried and paged" % why)))
        return Attempt("revoked", key, head, (reason,), {}, False, delivery)

    def call(gated, intent_key):
        return gated.revoke_approval(int(number), intent_key)

    # Act 1's own row, still open, is settled **before** the withdrawal lands:
    # afterwards the platform no longer shows the approval, and the row could only
    # end NOT_FOUND -- "may be written again" -- for a write that did land (r17).
    _settle_open_approvals(writer, host, number, head)

    try:
        # An `approval` kind, not a status write: the withdrawal is the approval's
        # other state, so its content is the same fact text (r16) and the object
        # the look-up answers carries that fact's hash -- on a code host a
        # `status_write` would read back as a `check`, and a fact read as a check
        # is another object.
        outcome = writer.send(host, call, kind="approval",
                              target=str(number),
                              body=fact(number, head, WITHDRAWN), key=key,
                              ttl_seconds=settle or 60)
    except Exception as exc:                       # noqa: BLE001 - one refusal
        code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
        return Attempt("revoke_failed", key, head,
                       (reason, refusal.make("revoke_failed", number,
                                             "the writer refused before the host "
                                             "was entered (%s: %s)"
                                             % (code, str(exc)[:300]))))
    settled = str(getattr(getattr(outcome, "result", None), "outcome", "") or "")
    if settled not in ("CONFIRMED", "LANDED"):
        return Attempt("revoke_failed", key, head,
                       (reason, refusal.make("revoke_failed", number,
                                             "the revoke is %s: %s"
                                             % (settled or "unrecorded",
                                                getattr(outcome, "why", "")
                                                or "no reason stated"))))
    return Attempt("revoked", key, head, (reason,), {}, True, outcome)


FINDINGS_CHECK = "governor-bar-findings"
#: What a text that does not fit a platform's one object ends with (r18): the
#: characters left out are counted, and nothing is cut without a word.
MISSING_LINE = "\n[%d characters of this list do not fit here and are not shown]"


def fit(text, limit):
    """The text as one platform object takes it: whole, or with its missing line.

    `post_findings` makes its body with this and the hosts must not cut: what is
    hashed is exactly what is sent (r18). A limit of 0 (a host that states none)
    leaves the text as it is.
    """
    text = str(text or "")
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        return text
    if limit <= 0 or len(text) <= limit:
        return text
    keep = min(limit, len(text))
    while keep > 0:
        note = MISSING_LINE % (len(text) - keep)
        if keep + len(note) <= limit:
            return text[:keep].rstrip() + note
        keep = limit - len(note)
    return (MISSING_LINE % len(text)).strip()[:limit]


def _text_limit(host):
    """The longest body the host carries in one text; 0 when it states none."""
    limit = getattr(host, "text_limit", 0)
    try:
        return int(limit or 0)
    except (TypeError, ValueError):
        return 0


def post_findings(host, pr, findings, *, writer, settle=None):
    """COU-4: a finding with no failing test is listed on the PR, and holds nothing.

    The frozen interface has one text-carrying write on a pull request, the
    check's summary, so the list goes there: one check per head, posted before
    the approval and read by you beside it. Nothing here feeds `evaluate` — a
    finding never withholds an approval and a council PASS never gives one.
    """
    lines = [one if isinstance(one, str) else json.dumps(one, sort_keys=True)
             for one in (findings or ())]
    if not lines:
        return Attempt("already", "", pr.head_sha, ())
    key = "%s:findings:%s:%s" % (KEY_PREFIX, int(pr.number), pr.head_sha[:40])
    if writer is None:
        return Attempt("refused", key, pr.head_sha, (refusal.make(
            "approval_refused", pr.number,
            "no remote writer was given"),))
    try:
        found = host.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.KEY_LOOKUP_MISSING:
            return Attempt("unknown", key, pr.head_sha, (refusal.make(
                "adapter_unknown", key, "the look-up failed (%s)" % exc.code),))
        found = None
    if found is not None:
        return Attempt("already", key, pr.head_sha, (), {}, False, found)
    summary = ("Findings, listed for the merge decision (COU-4): "
               + "; ".join("- %s" % line for line in lines))
    # One function makes the text, for the write and the hash (r18): what a
    # platform cannot take in one object ends with a line that counts what is
    # missing, and that fitted text is the intent's body -- so the row confirms
    # against exactly what was sent, never against a cut the host made.
    summary = fit(summary, _text_limit(host))

    def call(gated, intent_key):
        return gated.post_check(pr.head_sha, FINDINGS_CHECK, "neutral",
                                summary, intent_key)

    try:
        delivery = writer.send(host, call, kind="status_write",
                               target=str(pr.number), body=summary, key=key,
                               ttl_seconds=settle or 60)
    except Exception as exc:                      # noqa: BLE001
        return Attempt("unknown", key, pr.head_sha, (refusal.make(
            "adapter_unknown", key, "the list was not written (%s)"
            % (getattr(exc, "code", None) or type(exc).__name__)),))
    return Attempt("approved", key, pr.head_sha, (), {}, True, delivery)
