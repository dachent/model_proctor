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
import contextlib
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

import gate_base  # noqa: E402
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
#: The findings list's key: the request, the head, the list's own occasion and
#: the digest of its content (the digest and the occasion optional, so a key
#: written before either is still read). One shape, minted here and parsed by
#: `hosts.py` through `findings_parts`, never a second grammar.
FINDINGS_SHAPE = re.compile(
    r"^bvh:bar-approve:findings:(?P<number>\d+):(?P<head>[0-9a-f]{40})"
    r"(?::(?P<occasion>\d+):(?P<digest>[0-9a-f]{16})"
    r"|:(?P<old_digest>[0-9a-f]{16}))?$")


def findings_parts(key):
    """A findings key's (number, head, occasion, digest); `None` is not one.

    The occasion is `None` for a key written before it (the oldest shape), and
    the digest is `""` for a key written before that.
    """
    hit = FINDINGS_SHAPE.match(str(key or ""))
    if hit is None:
        return None
    occasion = hit.group("occasion")
    return (int(hit.group("number")), hit.group("head"),
            int(occasion) if occasion else None,
            hit.group("digest") or hit.group("old_digest") or "")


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


#: How long one act's lease is asked for (r21 (4)). The act's own worst case is
#: its host calls -- a withdrawal asks the request's head, writes the status and
#: deletes, then reads the object back, and the settle beside it does the same:
#: eight calls at a sixty-second transport budget is 480 s. A lease that ended
#: inside the act would be finding 8 again, so the ask is above that sum and the
#: act's own `settle` (a settle window, never a lease length) does not shorten it.
ACT_LEASE_SECONDS = 600


@contextlib.contextmanager
def _act(writer, settle):
    """One act of one pull request, under the writer's own held lease (r20 (8)).

    The earlier-withdrawal check, the key's look-up and the write of one pull
    request must not be interleaved with another governor's act on it: the
    store's remote-write lease is what makes them one act. A writer that cannot
    hold one (a scene's stand-in) writes no rows either, and is used as it is.
    """
    holding = getattr(writer, "holding", None) if writer is not None else None
    if not callable(holding):
        yield
        return
    with holding(max(int(settle or 60), ACT_LEASE_SECONDS)):
        yield


def _seen(view, account):
    """Is the governor's approval in the re-read? `None` when it cannot be told."""
    if view is None:
        return None
    approvals = tuple(str(one) for one in getattr(view, "approvals", ()) or ())
    if not account:
        # no account to look for: the host's own list is the word, and an empty
        # list is "no approval", never "cannot be told" (r20 (15))
        return bool(approvals)
    return account in approvals


def act_key(writer, number, head):
    """The key this act is written under: the base key and its occasion.

    The one name the evaluator, the hook and this write must agree on: a writer
    with its own intent store counts the confirmed opposite acts at the head (an
    approval after a withdrawal is another occasion), a stand-in without a store
    keeps the bare key. The action key a grant records is this one, so the grant
    is spent for exactly the act that asked.
    """
    return _occasion_key(writer, key_for(number, head))


def approve_one(host, read, verdict, *, writer=None, outcome_path=None,
                settle=None, account=None, grant_register=None,
                repository=None, bases=None, at=None):
    """The whole act, in the order the rules fix; nothing is written on doubt."""
    if read is None or getattr(read, "pr", None) is None:
        return record(outcome_path, Attempt(
            "refused", reasons=(refusal.make("adapter_unknown", "the PR",
                                             "no read to approve from"),)))
    pr = read.pr
    try:
        with _act(writer, settle):
            return _approve(host, read, verdict, writer=writer,
                            outcome_path=outcome_path, settle=settle,
                            account=account, grant_register=grant_register,
                            repository=repository, bases=bases, at=at)
    except Exception as exc:                       # noqa: BLE001 - the act's own
        return record(outcome_path, Attempt("unknown", "", pr.head_sha,
                                            (_act_refusal(exc),),
                                            host_says(read)))


def _carries(register, read, key, repository, bases, at):
    """The grant carrying this act now, asked with the pull request's own base.

    The base is always the pull request's own: `bases` is the project's declared
    names, and a caller that states none judges against `main` alone -- never a
    default that leaves the base out (S-2). What this asks in every case is the
    scope, the state, the expiry, the spend, the base and the store's restore.
    """
    import bar_evaluator as evaluator
    pr = read.pr
    base = str(getattr(pr, "base_ref", "") or "")
    return evaluator.carrying_grant(
        register, repository=str(repository or getattr(pr, "repo", "") or ""),
        number=pr.number, head=pr.head_sha, base=base, act_key=key, at=at,
        bases=tuple(bases or ("main",)))


def _grant_reason(register, grant, key, read, at):
    """Why the named grant does not carry this act, in the register's own words."""
    pr = read.pr
    try:
        if register.unaccepted_restore() is not None:
            return refusal.make(
                "grant_consumed", pr.number,
                "the store holds a restore no acceptance settled: no grant it "
                "holds can be spent")
        held = register.grant(str(grant.get("grant_id") or ""))
    except Exception as exc:                       # noqa: BLE001 - named
        return refusal.make(
            "grant_unread", pr.number, "the grant could not be read (%s: %s)"
            % (getattr(exc, "code", None) or type(exc).__name__,
               str(exc)[:200]))
    if str(getattr(held, "state", "")) != "active":
        return refusal.make("grant_consumed", pr.number,
                            "the grant is %r, not active" % (held.state,))
    expires = getattr(held, "expires_at", None)
    import bar_evaluator as evaluator
    when = evaluator.moment(at) if at else register.now()
    if not isinstance(expires, str) or not expires.strip() or (
            when and str(expires) <= when):
        return refusal.make(
            "grant_expired", pr.number,
            "the grant's expiry is %r: a grant with no end, or one past it, "
            "carries nothing" % (expires,))
    if str(getattr(held, "action_id", "") or "") not in ("", key):
        return refusal.make("grant_consumed", pr.number,
                            "the grant was spent by another act")
    return refusal.make("grant_consumed", pr.number,
                        "the grant does not name this act")


def _spend(register, grant, key):
    """Spend the grant for this act once; a spend by another act refuses."""
    grant_id = str(getattr(grant, "grant_id", "") or "")
    held = register.grant(grant_id)
    if held.consumed_at is None:
        register.consume_grant(grant_id, key,
                               "grant:%s:consume:%s" % (grant_id, key))
        return
    if str(held.action_id or "") != key:
        raise refusal.BarRefused("consume", "grant_consumed",
                                 "the grant was spent by another act")


def _approve(host, read, verdict, *, writer=None, outcome_path=None,
             settle=None, account=None, grant_register=None, repository=None,
             bases=None, at=None):
    """The approval's body: the grant, the check, the look-up and the send."""
    cfg_account = account if isinstance(account, str) else ""
    pr = read.pr
    head = pr.head_sha
    base = key_for(pr.number, head)
    try:
        key = act_key(writer, pr.number, head)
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
    grant = getattr(verdict, "grant", None)
    carried = None
    if grant:
        # AUT-1#2 (F-6): the write asks the one question itself before it acts:
        # the grant must name this repository, this request and this head, be
        # active, unexpired and spent by nobody or by exactly this act.
        if grant_register is None:
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make("grant_unread", pr.number,
                              "no grant register was handed in, so no grant can "
                              "be spent"),), host_says(read)))
        if not bases:
            # S-2: the base check has no default that leaves it out. A write
            # that names no project's bases cannot judge the base it writes
            # against, and a base it cannot judge carries no grant.
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make("bases_unread", pr.number,
                              "no declared bases were handed in: the pull "
                              "request's base cannot be judged, so no grant is "
                              "spent and nothing is sent"),), host_says(read)))
        carried = _carries(grant_register, read, key, repository, bases, at)
        if carried is None:
            return record(outcome_path, Attempt(
                "refused", key, head,
                (_grant_reason(grant_register, grant, key, read, at),),
                host_says(read)))
        if str(getattr(carried, "grant_id", "") or "") != str(
                grant.get("grant_id") or ""):
            # the verdict names one grant: that grant is the one that is spent.
            # Another grant of the scope that happens to carry the act is not
            # it -- otherwise a verdict naming a revoked grant would spend a
            # live one under that name.
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make(
                    "grant_consumed", pr.number,
                    "the verdict names %r; the grant carrying this act is %r"
                    % (grant.get("grant_id"),
                       getattr(carried, "grant_id", ""))),),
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
            return _withdrawn_after_a_move(
                host, pr, head, key, view, read, outcome_path, writer, settle,
                False, "the head is %s, the approved head was %s"
                % (view.head_sha[:12], head[:12]))
        if grant:
            # the approval of this act already stands: the grant that carried it
            # is spent now, so a later act cannot reuse it (F-7)
            try:
                _spend(grant_register, carried, key)
            except refusal.BarRefused as exc:
                return record(outcome_path, Attempt(
                    "refused", key, head,
                    (refusal.make(exc.code, pr.number, exc.detail),),
                    _after_view(view, read)))
            except Exception as exc:               # noqa: BLE001 - named
                code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
                return record(outcome_path, Attempt(
                    "refused", key, head,
                    (refusal.make("grant_unread", pr.number,
                                  "the grant could not be spent (%s: %s)"
                                  % (code, str(exc)[:200])),),
                    _after_view(view, read)))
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

    grant = getattr(verdict, "grant", None)
    if grant:
        # AUT-1#2: the exception is spent once, here, before the send. The same
        # act may go on under its own action id (a crash after the spend); a
        # second merge, on this or another head, may not.
        try:
            _spend(grant_register, carried, key)
        except refusal.BarRefused as exc:
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make(exc.code, pr.number, exc.detail),),
                host_says(read)))
        except Exception as exc:                   # noqa: BLE001 - named
            code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make("grant_unread", pr.number,
                              "the grant could not be read or spent (%s: %s)"
                              % (code, str(exc)[:200])),),
                host_says(read)))
        # and once more right before the send: a grant revoked, ended or
        # restored away after the spend carries nothing, and nothing is sent
        if _carries(grant_register, read, key, repository, bases, at) is None:
            return record(outcome_path, Attempt(
                "refused", key, head,
                (refusal.make("grant_expired", pr.number,
                              "the grant no longer carries this act: nothing is "
                              "sent"),), host_says(read)))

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
            reasons = [refusal.make(
                "adapter_unknown", key,
                "the write's outcome is %r: it is neither an approval nor a safe "
                "retry%s" % (state.lower(),
                             (" -- " + str(getattr(delivery, "why", "")))
                             if getattr(delivery, "why", "") else ""))]
        # r20 (4): a write that ended in doubt is re-read once, and a head that
        # has moved is withdrawn -- the host may hold the approval on a head
        # nobody evaluated
        view = _reread(host, pr.number)
        if view is not None and view.head_sha != head:
            return _withdrawn_after_a_move(
                host, pr, head, key, view, read, outcome_path, writer, settle,
                True, "the head moved to %s under a write that ended in doubt"
                % (view.head_sha[:12],), reasons)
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
        return _withdrawn_after_a_move(
            host, pr, head, key, view, read, outcome_path, writer, settle, True,
            "the head moved to %s between the approval and the re-read"
            % (view.head_sha[:12],))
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


def _withdrawn_after_a_move(host, pr, head, key, view, read, outcome_path,
                            writer, settle, sent, why, first=()):
    """The approval does not stand on this head: `revoke` is the one withdrawal.

    r20 (11): the withdrawal carries its own revoke key and its intent row, so a
    kill inside it is settled by the next tick, and a head that is reverted can be
    approved again (its occasion counts the withdrawal). The move's own reason is
    kept beside whatever ended the write.
    """
    withdrawn = revoke(host, int(pr.number), head,
                       reason=refusal.make("push_in_window", int(pr.number), why),
                       writer=writer, settle=settle)
    tried = tuple(first) + tuple(withdrawn.reasons)
    if withdrawn.state == "superseded":
        # a later approval of ours stands at the head the request now carries:
        # this attempt is moot, and nothing was deleted (S3-N7)
        return record(outcome_path, Attempt("superseded", key, head, tried,
                                            _after_view(view, read), sent, None))
    if withdrawn.state != "revoked":
        return record(outcome_path, Attempt(
            "revoke_failed", key, head,
            tried + (refusal.make("revoke_failed", int(pr.number),
                                  "the withdrawal did not answer: it is retried "
                                  "and paged"),),
            _after_view(view, read), sent, None))
    return record(outcome_path, Attempt("revoked", key, head, tried,
                                       _after_view(view, read), sent,
                                       withdrawn.delivery))


class ActsAtHead(NamedTuple):
    """One head's acts of ours, in the record's own order, and what stands."""

    acts: tuple = ()
    standing: bool = False


def what_stands(writer, number):
    """Per head of one request: our acts in the record's order, and what stands.

    The one rule (AM-1). The intent store is read once; the approvals and
    withdrawals of ours at a head are taken in the order the record holds them
    -- the occasion a key mints states which act in the sequence it is, and the
    two acts that share one (a withdrawal, and the approval that follows it)
    keep the record's own row order -- and the last **confirmed** one decides:
    an approval stands at its head, its withdrawal does not. An act whose
    outcome is not read back yet counts as standing until it is: the withdrawal
    may have landed and the approval may have, and neither is assumed away.

    Returns `{head: ActsAtHead}`. `None` when the writer keeps no intent store
    (a scene's stand-in); a store that cannot be read refuses by name.
    """
    listing = getattr(writer, "intents", None) if writer is not None else None
    if not callable(listing):
        return None
    try:
        rows = list(listing())
    except Exception as exc:                       # noqa: BLE001 - a read, refused
        why = refusal.BarRefused(
            "intents", "intent_unread",
            "the intent store could not be read (%s: %s)"
            % (getattr(exc, "code", None) or type(exc).__name__,
               str(exc)[:200]))
        # the interface's own code, kept for a caller that must name it there
        why.source_code = (getattr(exc, "code", None)
                           if getattr(exc, "code", None) in ifc.CODES else None)
        raise why from None
    by_head = {}
    for place, one in enumerate(rows):
        bar = parse_key(str(getattr(one, "key", "")))
        if bar is None or bar.number != int(number):
            continue
        confirmed = str(getattr(one, "state", "")).upper() == "CONFIRMED"
        by_head.setdefault(bar.head, []).append(
            (bar.occasion, place, bar, confirmed))
    out = {}
    for head, rows_at in by_head.items():
        rows_at.sort(key=lambda row: (row[0], row[1]))
        acts = tuple((row[2], row[3]) for row in rows_at)
        standing = False
        for bar, confirmed in acts:
            if not confirmed:
                standing = True        # not read back: it may have landed
                continue
            standing = bar.state == APPROVED
        out[head] = ActsAtHead(acts=acts, standing=standing)
    return out


def _standing_approval(writer, host, number, head):
    """Our own approval at the head the request now carries, if it stands.

    A Bitbucket approval belongs to the request, so a DELETE ends whatever we
    approved there. It is made only when no approval of ours stands at the head
    the request *now* carries (S3-N7): the ledger -- never the host -- is the
    evidence, read by `what_stands` (the acts at a head in the record's order,
    the last confirmed one deciding). The act this withdrawal ends (the same
    head) is not "later". A request or a ledger that cannot be read is not
    "no approval": the act refuses by name and is retried.
    """
    listing = getattr(writer, "intents", None) if writer is not None else None
    if not callable(listing):
        return None
    try:
        current = head_of(getattr(host.pr_state(int(number)), "head_sha", ""))
    except Exception as exc:                       # noqa: BLE001 - by its words
        raise refusal.BarRefused(
            "revoke", getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
            "the request cannot be read, so what it now carries is not "
            "known: %s" % (str(exc)[:200],)) from None
    try:
        heads = what_stands(writer, int(number)) or {}
    except refusal.BarRefused as exc:
        raise refusal.BarRefused("revoke", exc.code, exc.detail) from None
    one = heads.get(current)
    if one is not None and one.standing and current != head_of(head):
        return current
    return None


def _earlier_withdrawal(writer, key):
    """The withdrawal the ledger holds that came **after** this approval.

    The record's order decides (AM-1): the acts at the head are read by
    `what_stands`, and a withdrawal recorded after this act's own row means the
    bar has already taken this verdict away. Sending the approval again would
    put back what the bar withdrew -- and on a host whose withdrawal is an
    *absence*, it would post a new object for a verdict that no longer stands
    (r17). An act with no row yet is new and has nothing after it. A store that
    cannot be read refuses the act by name, as `_occasion_key` does.
    """
    bar = parse_key(key)
    listing = getattr(writer, "intents", None) if writer is not None else None
    if bar is None or bar.state != APPROVED or not callable(listing):
        return None
    try:
        heads = what_stands(writer, bar.number) or {}
    except refusal.BarRefused as exc:
        raise refusal.BarRefused("occasion", exc.code, exc.detail) from None
    one = heads.get(bar.head)
    if one is None:
        return None
    seen = False
    for act, _confirmed in one.acts:
        if act == bar:
            seen = True
            continue
        if seen and act.state == WITHDRAWN:
            return act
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


def _occasion_key(writer, base):
    """The key of **this act** at one PR and head: `base:<occasion>`.

    One key is one act, and the two acts at a head are the approval and its
    withdrawal. The occasion is 1 + the confirmed acts of the opposite state
    `what_stands` reads at the head, so a repeat of the same act reuses its key
    -- the writer answers a CONFIRMED key with the stored result and sends
    nothing, and an unsettled one is settled by the key's look-up -- while an
    act after the opposite one is a new key, sent exactly once. Nothing frozen:
    the row's own key carries it.

    A scene with no store (`writer=None` or a stand-in without a connection)
    keeps the bare base; it has no rows to count and no store to lie to.
    """
    bar = parse_key(base)
    listing = getattr(writer, "intents", None) if writer is not None else None
    if bar is None or not callable(listing):
        return base
    try:
        heads = what_stands(writer, bar.number) or {}
    except refusal.BarRefused as exc:
        # A store that cannot say which act this is refuses the act by name:
        # guessing the base key would send the act as an earlier one's repeat.
        raise refusal.BarRefused("occasion", exc.code, exc.detail) from None
    one = heads.get(bar.head)
    if one is None:
        return "%s:1" % (base,)
    count = sum(1 for act, confirmed in one.acts
                if confirmed and act.state != bar.state)
    return "%s:%d" % (base, count + 1)


def revoke(host, number, head, *, reason, writer=None, settle=None):
    """Withdraw the governor's approval at a head, through the one writer.

    LED-4: the revoke is a remote write like the others. It carries its own
    intent key (`revoke_key_for`), the row is written **before** the call, and a
    reply lost to a kill is settled by the look-up of that key on the next tick
    (`RemoteWriter.settle`), never guessed. Without a writer (a scene with no
    store) the call is the host's own and no row is claimed. It is the **one**
    way to withdraw (r20 (11)), and the whole act -- the open approval settled
    first, then the occasion, then the write -- is one act under the writer's
    lease (r20 (8), (13)).
    """
    try:
        with _act(writer, settle):
            return _withdraw(host, number, head, reason=reason, writer=writer,
                             settle=settle)
    except Exception as exc:                       # noqa: BLE001 - the act's own
        return Attempt("revoke_failed", revoke_key_for(number, head), head,
                       (reason, _act_refusal(exc)))


def _withdraw(host, number, head, *, reason, writer=None, settle=None):
    """The withdrawal's body: settle what it ends, choose the occasion, write."""
    base = revoke_key_for(number, head)
    if writer is None:
        try:
            delivery = host.revoke_approval(int(number), base)
        except Exception as exc:                   # noqa: BLE001 - one refusal
            delivery, why = None, getattr(exc, "code", None) or "unknown"
        else:
            why = ""
        if delivery is None:
            return Attempt("revoke_failed", base, head,
                           (reason, refusal.make("revoke_failed", number,
                                                 "the revoke did not answer (%s): "
                                                 "it is retried and paged" % why)))
        return Attempt("revoked", base, head, (reason,), {}, False, delivery)

    def call(gated, intent_key):
        return gated.revoke_approval(int(number), intent_key)

    # Act 1's own row, still open, is settled **before** the occasion is counted
    # and before the withdrawal lands: afterwards the platform no longer shows the
    # approval, and the row could only end NOT_FOUND -- "may be written again" --
    # for a write that did land (r17); and a withdrawal that does not count the
    # approval it ends mints the approval's own occasion again (r20 (13)).
    try:
        standing = _standing_approval(writer, host, number, head)
    except refusal.BarRefused as exc:
        return Attempt("revoke_failed", base, head,
                       (reason, refusal.make(exc.code, number, exc.detail)))
    if standing is not None:
        # S3-N7: the LEDGER holds a later approval of ours at the head the
        # request now carries -- deleting it would end an approval this act
        # never gave -- and the words say where that evidence is
        return Attempt(
            "superseded", base, head,
            (reason, refusal.make("approval_superseded", number,
                                  "the ledger holds a later approval at %s: "
                                  "nothing is deleted" % head_of(standing)[:12])),
            {}, False, None)
    _settle_open_approvals(writer, host, number, head)
    try:
        key = _occasion_key(writer, base)
    except refusal.BarRefused as exc:
        return Attempt("revoke_failed", base, head,
                       (reason, refusal.make(exc.code, number, exc.detail)))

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


#: The list's own first line: one finding a line below it, in the judge's order.
FINDINGS_HEADER = "Findings, listed for the merge decision (COU-4):"
#: What a head says once its list has become empty (r23 (5)).
NO_FINDINGS = "no open findings"


def findings_text(lines):
    """The list as it is posted: the header, then one finding a line, in order."""
    return FINDINGS_HEADER + "".join("\n- %s" % line for line in lines)


def findings_lines(text):
    """The findings a posted list states, in the order it states them.

    The text is read with `gate_base.lines_of`, the one row splitter: a finding
    ends at LF, a CR before the LF belongs to the end (a host that answers CRLF
    states the same findings as one that answers LF, so `findings_digest` is the
    same key), and U+2028 inside a finding is a character, not a line end.
    """
    rows = gate_base.lines_of(text)[1:]
    return [one[2:] if one.startswith("- ") else one for one in rows]


def findings_digest(text):
    """The content digest of one list: over its lines **sorted** (r23 (6)).

    The same findings in another order are the same list -- one key, one object --
    and the text keeps the judge's order. One function, both sides: the hosts
    digest what they read with it, and `findings_key` with it.
    """
    return hashlib.sha256("\n".join(sorted(findings_lines(text))).encode(
        "utf-8")).hexdigest()[:16]


def _act_refusal(exc):
    """The reason for a failure that escaped an act: named for what it was.

    Only a lease failure is called a lease failure (r23 (9)); anything else is its
    own name, and nothing is claimed either way.
    """
    code = getattr(exc, "code", None)
    call = str(getattr(exc, "call", "") or "")
    if code in (ifc.LEASE_HELD, ifc.LEASE_NOT_HELD, ifc.LEASE_INVALID,
                ifc.LOCK_HELD):
        if call == "settle":
            # r24: the host was already asked -- what is known is that the write
            # went out and cannot be unsent; the row stays in doubt
            return refusal.make("adapter_unknown", "",
                                "the lease ended before the landing: the write "
                                "was sent and is not confirmed; the next sweep "
                                "reads it back")
        return refusal.make("approval_refused", "",
                            "the act's remote-write lease was not taken (%s): "
                            "nothing is sent" % code)
    return refusal.make("adapter_unknown", "",
                        "the act failed (%s: %s): nothing is claimed"
                        % (code or type(exc).__name__, str(exc)[:200]))


def post_findings(host, pr, findings, *, writer, settle=None):
    """COU-4: a finding with no failing test is listed on the PR, and holds nothing.

    The frozen interface has one text-carrying write on a pull request, the
    check's summary, so the list goes there: one check per head, posted before
    the approval and read by you beside it. Nothing here feeds `evaluate` — a
    finding never withholds an approval and a council PASS never gives one.

    A list that becomes **empty** is posted too (r23 (5)): "no open findings" for
    that head, once, and only when a list stood there before -- the ledger says,
    its own rows for this request and head. An empty answer with nothing to
    retract is `already`, as it always was.
    """
    lines = [one if isinstance(one, str) else json.dumps(one, sort_keys=True)
             for one in (findings or ())]
    blank = not lines
    if blank:
        lines = [NO_FINDINGS]
    # One function makes the text, for the write and the hash (r18): what a
    # platform cannot take in one object ends with a line that counts what is
    # missing, and that fitted text is the intent's body -- so the row confirms
    # against exactly what was sent, never against a cut the host made.
    summary = fit(findings_text(lines), _text_limit(host))
    key = findings_key(pr.number, pr.head_sha, summary,
                       _findings_occasion(writer, pr, findings_digest(summary)))
    if writer is None:
        return Attempt("refused", key, pr.head_sha, (refusal.make(
            "approval_refused", pr.number,
            "no remote writer was given"),))
    if blank and not _list_stood(writer, pr):
        return Attempt("already", key, pr.head_sha, ())
    try:
        with _act(writer, settle):
            return _list(host, pr, summary, key, writer, settle)
    except Exception as exc:                      # noqa: BLE001 - the act's own
        return Attempt("unknown", key, pr.head_sha, (_act_refusal(exc),))


def _list_stood(writer, pr):
    """Did a findings list of ours stand at this request and head? (the ledger)"""
    listing = getattr(writer, "intents", None)
    if not callable(listing):
        return False
    head = head_of(pr.head_sha)
    try:
        rows = list(listing("CONFIRMED"))
    except Exception:                              # noqa: BLE001 - a read, refused
        return False
    for one in rows:
        hit = re.match(r"^bvh:bar-approve:findings:(\d+):([0-9a-f]{40})",
                       str(getattr(one, "key", "")))
        if hit and int(hit.group(1)) == int(pr.number) and hit.group(2) == head:
            return True
    return False


def findings_key(number, head, text, occasion=1):
    """The key of one findings list: its head, its occasion, its content.

    A changed list is another object, never a silent "already" (r20 (7d)): the
    old list stays where it was posted, and the newest is the one posted last.
    The occasion is the list's own sequence (S-4/S-5), minted like the
    approval's: the list that stands keeps its key, and any other list at the
    head -- including one that returns to an earlier text -- is the next
    occasion, so its write is a new intent and not a confirmed key's stored
    answer. The digest is 16 hex; both the occasion and the digest are optional
    in the grammar, so a key written before either is still read.
    """
    return "%s:findings:%s:%s:%d:%s" % (KEY_PREFIX, int(number), head_of(head),
                                        int(occasion), findings_digest(text))


def _findings_occasion(writer, pr, digest):
    """The occasion of this list at this head: the standing one, or the next.

    The confirmed findings rows of this request and head are the list's own
    history: a row whose digest is this list's is the list that stands (its key
    is reused, so the read is `already`), and any other list is the next
    occasion. A store that cannot be read refuses the act by name, as
    `_occasion_key` does.
    """
    listing = getattr(writer, "intents", None) if writer is not None else None
    if not callable(listing):
        return 1
    try:
        rows = list(listing("CONFIRMED"))
    except Exception as exc:                       # noqa: BLE001 - a read, refused
        raise refusal.BarRefused(
            "occasion", "intent_unread",
            "the intent store could not be read (%s: %s)"
            % (getattr(exc, "code", None) or type(exc).__name__,
               str(exc)[:200])) from None
    head = head_of(pr.head_sha)
    latest, top = None, 0
    for one in rows:
        parts = findings_parts(getattr(one, "key", ""))
        if parts is None or parts[0] != int(pr.number) or parts[1] != head:
            continue
        occasion = parts[2] or 1
        top = max(top, occasion)
        if latest is None or occasion >= latest[0]:
            latest = (occasion, parts[3])
    if latest is not None and latest[1] == digest:
        return latest[0]
    return top + 1


def _list(host, pr, summary, key, writer, settle):
    """The findings body: the look-up, the write, and the host's own word."""
    def call(gated, intent_key):
        return gated.post_check(pr.head_sha, FINDINGS_CHECK, "neutral",
                                summary, intent_key)

    try:
        found = host.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.KEY_LOOKUP_MISSING:
            return Attempt("unknown", key, pr.head_sha, (refusal.make(
                "adapter_unknown", key, "the look-up failed (%s)" % exc.code),))
        found = None
    if found is not None:
        return Attempt("already", key, pr.head_sha, (), {}, False, found)
    try:
        delivery = writer.send(host, call, kind="status_write",
                               target=str(pr.number), body=summary, key=key,
                               ttl_seconds=settle or 60)
    except Exception as exc:                      # noqa: BLE001
        return Attempt("unknown", key, pr.head_sha, (refusal.make(
            "adapter_unknown", key, "the list was not written (%s)"
            % (getattr(exc, "code", None) or type(exc).__name__)),))
    # r20 (7a): the word comes from the write's own outcome ...
    outcome = str(getattr(getattr(delivery, "result", None), "outcome", "") or "")
    if outcome.upper() not in ("LANDED", "CONFIRMED", "READ_BACK"):
        return Attempt("unknown", key, pr.head_sha, (refusal.make(
            "adapter_unknown", key, "the write ended %r: no list is claimed%s"
            % (outcome.lower() or "unrecorded",
               (" -- " + str(getattr(delivery, "why", "")))
               if getattr(delivery, "why", "") else "")),), {}, True, delivery)
    # ... and from what the host states **now**: a list it no longer shows is not
    # there, whatever the store's row says (r20 (7b))
    try:
        host.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.KEY_LOOKUP_MISSING:
            return Attempt("unknown", key, pr.head_sha, (refusal.make(
                "adapter_unknown", key,
                "the store says the list was written and the host does not "
                "state it: nothing is claimed"),), {}, True, delivery)
        return Attempt("unknown", key, pr.head_sha, (refusal.make(
            "adapter_unknown", key, "the re-read failed (%s)" % exc.code),),
            {}, True, delivery)
    except Exception as exc:                      # noqa: BLE001 - unreadable
        return Attempt("unknown", key, pr.head_sha, (refusal.make(
            "adapter_unknown", key, "the re-read failed (%s)"
            % type(exc).__name__),), {}, True, delivery)
    return Attempt("approved", key, pr.head_sha, (), {}, True, delivery)
