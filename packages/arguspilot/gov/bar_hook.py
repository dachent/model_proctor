"""The bar's seam in the governor: one hook the tick calls, one place it is built.

`gov.register("bar", ...)` names the seam (S7a's registry); this module installs
it from the configuration at the governor's start, so the tick asks for the bar
the way it asks for seats or the heartbeat — and a governor whose config names no
bar simply has none.

What the hook does each tick, through the shipped `bar.decide` and the shipped
writers, never a second copy of them:

  * the **drift read** over the refs the project relies on, with the expected
    settings the project was onboarded with; a page goes through the governor's
    own `pages` module, and the reader's state is saved beside the state root so
    a restart keeps the schedule and the retries;
  * **one decide-and-approve per open PR** into each governed base: the verdict
    from `bar.decide`, the write from `bar.approval.approve_one` through the
    governor's `RemoteWriter` and its gate;
  * the **revokes** the drift read names — an approval whose base moved or whose
    grant expired — through `bar.approval.revoke`.

Nothing here decides anything itself, and nothing here writes outside the
governor's writer and page path.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
_CORE = os.path.join(_REPO, "core")
_BAR = os.path.join(_PKG, "bar")
for _path in (_CORE, _BAR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "BarHook"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ()
STATE_NAME = "bar-drift.json"


class HookRefused(RuntimeError):
    """The hook cannot be built from this configuration."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s refused (%s): %s" % (call, code, self.detail))


class Hook:
    """The bar as the tick sees it: a drift read, a decide, an approval, a revoke."""

    def __init__(self, *, host, writer=None, refs=(), expected=None, bases=(),
                 accounts=None, receipts=None, rulings=None, trees=None,
                 page=None, posted=None, account="", state_path=None,
                 settle=60, check_authors=None, gate=None):
        self.host = host
        self.writer = writer
        self.refs = tuple(refs or ())
        self.expected = dict(expected or {})
        self.bases = tuple(bases or ())
        self.accounts = dict(accounts or {})
        self.receipts = receipts
        self.rulings = rulings
        self.trees = trees or {}
        self.page = page
        self.posted = posted
        self.account = account
        self.state_path = state_path
        self.settle = settle
        self.check_authors = dict(check_authors or {})
        self.gate = gate
        self.last = {}

    # -- the drift read ----------------------------------------------------
    def reader(self, read=None):
        import drift
        def settings(ref):
            return (read or self.host.read_settings)(ref)
        kwargs = {"read": settings, "expected": self.expected, "page": self.page,
                  "posted": self.posted}
        if self.state_path and os.path.isfile(self.state_path):
            return drift.Reader.load(self.state_path, **kwargs)
        return drift.Reader(**kwargs)

    def drift(self, reader, now=None, webhook=None, revokes=(), expiring=()):
        one = reader.tick(now=now, webhook=webhook, refs=self.refs,
                          revokes=revokes, expiring=expiring)
        if self.state_path:
            reader.save(self.state_path)
        return one

    # -- one tick ----------------------------------------------------------
    def tick(self, governor=None, report=None, now=None, webhook=None):
        """The whole hook for one tick; the report gets a dict, never a raise."""
        if isinstance(now, str):
            now = None            # the tick's stamp is ISO; the reader keeps its clock
        out = {"refs": list(self.refs), "prs": [], "revokes": [],
               "drift": None, "refused": None}
        try:
            reader = self.reader()
            one = self.drift(reader, now=now, webhook=webhook)
            out["drift"] = one.as_dict()
            for pr, head, key, reason in one.revokes:
                import approval
                gated = self.gate.gated_code_host(self.host) if self.gate                     else self.host
                answer = approval.revoke(gated, int(pr), str(head),
                                         reason=_reason(reason))
                out["revokes"].append(answer.as_dict())
            for base in self.bases:
                for pr in self._open(base):
                    out["prs"].append(self._one(pr))
        except Exception as exc:                   # noqa: BLE001 - one refusal
            out["refused"] = {"call": getattr(exc, "call", "bar"),
                              "code": getattr(exc, "code", None)
                              or ifc.ADAPTER_UNKNOWN,
                              "detail": "%s: %s" % (type(exc).__name__,
                                                    str(exc)[:800])}
        self.last = out
        if report is not None:
            holder = getattr(report, "bar", None)
            if isinstance(holder, dict):
                holder.update(out)
            else:
                report.bar = out
        return out

    def _open(self, base):
        try:
            return [one for one in self.host.list_prs(base) or ()
                    if str(getattr(one, "state", "")).lower() in ("open", "opened")]
        except Exception:                          # noqa: BLE001 - one refusal
            return []

    def _one(self, pr):
        import approval
        import decision
        import inventory
        host_readers = decision.from_host(self.host, pr)             if hasattr(self.host, "changed_paths") else {}
        stores = decision.Stores(
            diff=host_readers.get("diff"),
            tested_tree=self.trees.get(int(getattr(pr, "number", 0))),
            receipts=self.receipts, rulings=self.rulings,
            accounts=self.accounts, texts=host_readers.get("texts"),
            check_authors=lambda _pr: self.check_authors)
        answer = decision.decide(self.host, int(pr.number), stores)
        out = {"number": int(pr.number), "approved": answer.approved,
               "codes": answer.codes, "unread": list(answer.unread),
               "attempt": None, "stale_revoked": []}
        # an approval of ours on a head that is no longer this PR's head stands
        # on nothing: withdrawn here, with the head it was given at
        for old in self._ours_elsewhere(pr):
            import approval
            gated = self.gate.gated_code_host(self.host) if self.gate                 else self.host
            answer_revoke = approval.revoke(
                gated, int(pr.number), old,
                reason=_reason("head_moved"))
            out["stale_revoked"].append(answer_revoke.as_dict())
        if answer.approved:
            gated = self.gate.gated_code_host(self.host) if self.gate                 else self.host
            attempt = approval.approve_one(
                gated, answer.read, answer.verdict, writer=self.writer,
                outcome_path=self._outcome_path(), settle=self.settle,
                account=self.account)
            out["attempt"] = attempt.as_dict()
        return out

    def _ours_elsewhere(self, pr):
        """Heads this PR carries our approval at, other than its head now."""
        try:
            pairs = tuple(self.host.approvals_at(int(pr.number),
                                                 getattr(pr, "head_sha", "")) or ())
        except Exception:                          # noqa: BLE001 - unknown
            return ()
        out = []
        for account, head in pairs:
            if not head or head == getattr(pr, "head_sha", None):
                continue
            if self.account and getattr(account, "id", "") != self.account:
                continue
            out.append(head)
        return out

    def _outcome_path(self):
        if not self.state_path:
            return None
        return os.path.join(os.path.dirname(self.state_path),
                            "bar-outcomes.jsonl")


def _reason(code):
    import refusal
    return refusal.make(code or "base_moved", "the drift read",
                        "the approval this relied on is withdrawn")


def build(config, *, host=None, writer=None, page=None, posted=None,
          state_root=None, gate=None):
    """The hook a governor's config names, or `None` when it names none."""
    body = (config or {}).get("bar")
    if not body:
        return None
    if not isinstance(body, dict):
        raise HookRefused("build", ifc.REQUEST_INVALID,
                          "the bar block is not an object")
    host = body.get("host") or host
    if host is None:
        raise HookRefused("build", ifc.ARGUMENT_MISSING,
                          "no code host: the bar reads one")
    state_path = None
    if state_root:
        state_path = os.path.join(str(state_root), STATE_NAME)
    return Hook(host=host, writer=writer, refs=body.get("refs") or (),
                expected=body.get("expected") or {},
                bases=body.get("bases") or (), accounts=body.get("accounts"),
                receipts=body.get("receipts"), rulings=body.get("rulings"),
                trees=body.get("trees") or {}, page=page, posted=posted,
                account=str(body.get("account") or ""), state_path=state_path,
                settle=body.get("settle") or 60,
                check_authors=body.get("check_authors") or {}, gate=gate)


def install(config, **kwargs):
    """Register the seam; a config without a bar block registers nothing."""
    import gov
    hook = build(config, **kwargs)
    if hook is not None:
        gov.register("bar", hook.tick)
    return hook
