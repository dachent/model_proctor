"""The bar's seam in the governor: one hook the tick calls, one place it is built.

`gov.register("bar", ...)` names the seam (S7a's registry); this module builds it
from the **configuration file** at the governor's start, and it builds every
reader itself, out of stores that exist:

  * **accounts** from the project config (`core/project_config`);
  * **receipts** from the receipt store (`core/receipt_store`);
  * **rulings** from the grant register (`core/grant_register.pinned_scopes`);
  * **the tested tree** from the newest sprint A/B verdict in the control store;
  * **the check authors** from the host (`check_authors`), never a constant `{}`;
  * **the diff and the head's texts** from the host.

A config cannot carry a Python callable — it is JSON — so nothing here is taken
from it but names, refs and the account. Each tick the hook does the drift read
(pages through `gov/pages`, once per condition), one decide per open PR, the
approval through the governor's `RemoteWriter` and gate, and the revoke of every
approval of ours whose decision now refuses — on another head or on this one. A
revoke that did not answer is kept and retried until the host shows it gone.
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
OUTCOMES_NAME = "bar-outcomes.jsonl"
LISTS = ("agent", "owner", "governor")
KEY_HEAD = __import__("re").compile(r"([0-9a-f]{40})")


def _page_key(reason):
    """The page's key is a `bvh:` intent id, as `pages.page` requires."""
    import hashlib
    digest = hashlib.sha256(("%s|%s|%s" % (reason.code, reason.subject,
                                           reason.detail)).encode("utf-8"))
    return "bvh:page:bar:%s:%s" % (reason.code, digest.hexdigest()[:16])


class HookRefused(RuntimeError):
    """The hook cannot be built: a name it needs is missing from the config."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s refused (%s): %s" % (call, code, self.detail))


class Hook:
    """The bar as the tick sees it: a drift read, a decide, an approval, a revoke."""

    def __init__(self, *, host, account, writer=None, gate=None, refs=(),
                 expected=None, bases=(), accounts=None, receipts=None,
                 rulings=None, trees=None, page=None, posted=None,
                 state_path=None, settle=60, check_authors=None,
                 reports=None):
        if not isinstance(account, str) or not account.strip():
            raise HookRefused("build", ifc.ARGUMENT_MISSING,
                              "the bar needs the account it approves as")
        self.host = host
        self.account = account.strip()
        self.writer = writer
        self.gate = gate
        self.refs = tuple(refs or ())
        self.expected = dict(expected or {})
        self.bases = tuple(bases or ())
        self.accounts = accounts or (lambda: {})
        self.receipts = receipts or (lambda pr: tuple())
        self.rulings = rulings or (lambda: tuple())
        self.trees = trees or (lambda pr: None)
        self.check_authors = check_authors or (
            lambda pr: getattr(self.host, "check_authors", lambda sha: None)(
                pr.head_sha))
        self.page = page
        self.posted = posted
        self.state_path = state_path
        self.settle = settle
        self.reports = reports
        self.pending_revokes = []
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
            now = None
        out = {"refs": list(self.refs), "prs": [], "revokes": [], "drift": None,
               "refused": None, "prs_unread": None}
        try:
            reader = self.reader()
            one = self.drift(reader, now=now, webhook=webhook,
                             revokes=self.pending_revokes)
            self.pending_revokes = []
            out["drift"] = one.as_dict()
            for reason in one.revokes:
                # the drift's revoke names the PR and its intent key; the head
                # is the key's own tail
                hit = KEY_HEAD.search(str(reason.detail or reason.subject or ""))
                head = hit.group(1) if hit else None
                self._revoke(reason.subject, reason.code, out, head)
            for base in self.bases:
                listed, why = self._open(base)
                if listed is None:
                    out["prs_unread"] = why
                    continue
                for pr in listed:
                    out["prs"].append(self._one(pr, out))
        except Exception as exc:                   # noqa: BLE001 - one refusal
            out["refused"] = {"call": getattr(exc, "call", "bar"),
                              "code": getattr(exc, "code", None)
                              or ifc.ADAPTER_UNKNOWN,
                              "detail": "%s: %s" % (type(exc).__name__,
                                                    str(exc)[:800])}
        if self.state_path:
            self._save()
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
            return ([one for one in self.host.list_prs(base) or ()
                     if str(getattr(one, "state", "")).lower() in ("open",
                                                                   "opened")],
                    "")
        except Exception as exc:                   # noqa: BLE001 - named
            return None, getattr(exc, "code", None) or type(exc).__name__

    def _one(self, pr, out):
        import approval
        import decision
        number = int(getattr(pr, "number", 0))
        stores = decision.Stores(
            diff=getattr(self.host, "changed_paths", None),
            tested_tree=lambda _pr: self.trees(_pr),
            receipts=self.receipts, rulings=self.rulings,
            accounts=self.accounts, texts=self._texts, check_authors=self.check_authors,
            expected_contains=bool(self._expect_tree(pr)))
        cfg = {"contains": None}
        answer = decision.decide(self.host, number, stores, cfg=cfg)
        entry = {"number": number, "approved": answer.approved,
                 "codes": answer.codes, "unread": list(answer.unread),
                 "attempt": None, "stale_revoked": []}
        if answer.approved:
            attempt = approval.approve_one(
                self._gated(), answer.read, answer.verdict, writer=self.writer,
                outcome_path=self._outcome_path(), settle=self.settle,
                account=self.account)
            entry["attempt"] = attempt.as_dict()
        if not answer.approved:
            # an approval of ours on a head whose decision now refuses is
            # withdrawn — on another head or on this one
            for head in self._ours(pr):
                self._revoke(number, "head_moved" if head != getattr(pr, "head_sha", "")
                             else "approval_revoked", entry, head)
        return entry

    def _texts(self, pr):
        """The head's own texts, from the host: the commit, the title, the body."""
        try:
            out = [("commit", self.host.commit_message(pr.head_sha))]
            title, body = self.host.pr_text(pr.number)
            out.append(("title", title))
            out.append(("body", body))
            return tuple(out)
        except Exception as exc:                   # noqa: BLE001 - not read
            raise ifc.InterfaceRefused("CodeHost", "pr_text",
                                       ifc.ADAPTER_UNKNOWN, str(exc))

    def _expect_tree(self, pr):
        """Into `main` the tree test; into a sprint branch the compare."""
        return str(getattr(pr, "base_ref", "")) == "main"

    def _gated(self):
        return self.gate.gated_code_host(self.host) if self.gate else self.host

    def _ours(self, pr):
        """Every head this PR carries an approval of ours at."""
        try:
            pairs = tuple(self.host.approvals_at(int(pr.number),
                                                 getattr(pr, "head_sha", "")) or ())
        except Exception:                          # noqa: BLE001 - unknown
            return ()
        return [head for account, head in pairs
                if head and getattr(account, "id", "") == self.account]

    def _revoke(self, number, code, entry, head=None):
        import approval
        import refusal
        try:
            answer = approval.revoke(self._gated(), int(number), str(head),
                                     reason=refusal.make(code, str(number), ""))
        except Exception as exc:                   # noqa: BLE001 - kept
            answer = approval.Attempt(
                "revoke_failed", "", str(head),
                (refusal.make(code, str(number), ""),
                 refusal.make("revoke_failed", str(number),
                              getattr(exc, "code", None) or "unknown")))
        entry["stale_revoked"].append(answer.as_dict())
        if answer.state == "revoke_failed":
            self.pending_revokes.append((int(number), str(head), code))
            self._page(refusal.make("revoke_failed", str(number),
                                    "the host did not show it gone: retried"),
                       "revoke_failed:%s:%s" % (number, head))
        return answer

    def _page(self, reason, key):
        if self.page is None:
            return None
        try:
            return self.page(reason, key)
        except Exception:                          # noqa: BLE001 - the page's own
            return None

    def _outcome_path(self):
        if not self.state_path:
            return None
        return os.path.join(os.path.dirname(self.state_path), OUTCOMES_NAME)

    def _save(self):
        body = {"pending_revokes": [list(one) for one in self.pending_revokes]}
        try:
            with open(self.state_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(body, sort_keys=True))
        except OSError:
            pass

    def _load(self):
        if not self.state_path or not os.path.isfile(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8-sig") as handle:
                body = json.load(handle)
        except (OSError, ValueError):
            return
        if isinstance(body, dict):
            self.pending_revokes = [tuple(one) for one in
                                    body.get("pending_revokes") or ()]


def _reader_for(name, body):
    """A reader the config cannot carry: it is built from the stores, or refused."""
    return None


def build(config, *, host=None, writer=None, page=None, posted=None,
          state_root=None, gate=None, conn=None, ledger=None):
    """The hook a governor's config names, with every reader built here."""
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
    account = str(body.get("account") or "").strip()
    if not account:
        raise HookRefused("build", ifc.ARGUMENT_MISSING,
                          "the config names no account: an approval of another "
                          "account's head is never ours to withdraw")
    accounts = _accounts_reader(body, conn)
    receipts = _receipts_reader(body, conn, ledger, host)
    rulings = _rulings_reader(body, conn)
    trees = _trees_reader(body, conn)
    state_path = os.path.join(str(state_root), STATE_NAME) if state_root else None
    hook = Hook(host=host, account=account, writer=writer, gate=gate,
                refs=body.get("refs") or (), expected=body.get("expected") or {},
                bases=body.get("bases") or (), accounts=accounts,
                receipts=receipts, rulings=rulings, trees=trees, page=page,
                posted=posted, state_path=state_path,
                settle=body.get("settle") or 60)
    hook._load()
    return hook


def _accounts_reader(body, conn):
    """The project's accounts, from its config; a missing block answers nothing."""
    def read():
        import project_config
        source = body.get("accounts")
        if isinstance(source, dict):
            return source
        if not source:
            return {}
        try:
            return project_config.load(source)
        except Exception as exc:                   # noqa: BLE001 - not read
            raise ifc.InterfaceRefused("ProjectConfig", "load",
                                       ifc.ADAPTER_UNKNOWN, str(exc))
    return read


def _receipts_reader(body, conn, ledger=None, host=None):
    """The acceptance receipt for the head's tree, from the receipt store.

    The store's own table is read for one row at this tree whose terminal status
    is a pass, and the row is validated through the store's own `validate`.
    """
    def read(pr):
        import receipt_store
        import refusal
        if conn is None:
            raise ifc.InterfaceRefused("ReceiptStore", "read",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no control store is open")
        head = str(getattr(pr, "head_sha", "") or "")
        tree = head
        reader = getattr(host, "tree_of", None)
        if callable(reader):
            try:
                tree = str(reader(head) or head)
            except Exception:                      # noqa: BLE001 - the head sha
                tree = head
        row = conn.execute(
            "SELECT id FROM receipts WHERE tree_hash=? AND "
            "terminal_status='passed' ORDER BY rowid DESC LIMIT 1", (tree,)
        ).fetchone()
        if row is None:
            return (refusal.make("receipt_missing", tree[:12],
                                 "no acceptance receipt validates for this "
                                 "tree"),)
        store = receipt_store.ReceiptStore(ledger or conn)
        try:
            one = store.validate(row[0], tree)
        except Exception as exc:                   # noqa: BLE001 - named
            return (refusal.make("receipt_missing", tree[:12],
                                 getattr(exc, "code", None) or "unreadable"),)
        if one is None:
            return (refusal.make("receipt_missing", tree[:12],
                                 "the receipt does not validate for this tree"),)
        return tuple()
    return read


def _rulings_reader(body, conn):
    """The ruling scopes the register pins, through the register itself."""
    def read():
        import grant_register
        if conn is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "read",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no control store is open")
        register = grant_register.AuthorityRegister(
            body.get("db") or getattr(conn, "database", "") or "")
        return tuple((register.pinned_scopes() or {}).items())
    return read


def _trees_reader(body, conn):
    """The tested tree of the newest sprint A/B verdict, from the control store."""
    def read(pr):
        import ab_verdict
        sprint = str(body.get("sprint") or "").strip()
        if conn is None or not sprint:
            return None
        rows = ab_verdict._verdicts(conn, sprint)
        if not rows:
            return None
        return rows[0].get("b_tree_sha")
    return read


def install(config, **kwargs):
    """Register the seam; a config without a bar block registers nothing."""
    import gov
    hook = build(config, **kwargs)
    if hook is not None:
        gov.register("bar", hook.tick)
    return hook
