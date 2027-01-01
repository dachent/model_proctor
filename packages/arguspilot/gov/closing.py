#!/usr/bin/env python3
"""closing — per landed ticket, one step per tick toward Done (CLO-1).

Nothing shipped closed a ticket: `ClosureRecord.issue`, `DoneGate.ask` and
`DoneGate.close` had no caller. This module is that caller, one step per tick
for every ticket whose branch `item_receipts.landed()` says has landed, so a
kill between any two steps loses nothing.

  1. `receipts_waiting` — J-a's `gov/item_receipts.py`: `items_for` names the
     items without a passed receipt; `issue` writes them this tick.
  2. `ambiguous` / `unreadable` — `owner_rule.for_ticket` read the register:
     two definitional rulings fit this ticket, or the register cannot be read.
  3. `verdict_waiting` — the ticket's sprint has no usable A/B verdict and no
     waiver (`sprint_ab.store`, written outside the tick).
  4. `record_issued` — `ClosureRecord.issue`; the owner's rule is passed when
     one fits, `owner_rule.NONE` (the reader's proof that none does) otherwise.
  5. `asked` — `DoneGate.ask` once; `dispatch.ask_done`'s read-back is what
     allows it, never a second question.
  6. `done` — the owner's line's grant (`gov/owner_channel.py`, staged before
     this module), `DoneGate.close`, the ledger's ticket state read back DONE.

The owner's acceptance for an ordinary ticket is the `DONE` line itself: it
names the record's hash, and the record carries the acceptance text's hash; the
ask page prints the acceptance text in full. A definitional ruling that appears
after the ask makes the record stale (`done_ask`'s own `is_current`).

Stdlib only, Python 3.10.
"""
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE), str(_HERE.parent)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import closure_record  # noqa: E402
import closure_verdict  # noqa: E402
import done_ask  # noqa: E402
import item_receipts  # noqa: E402
import owner_rule  # noqa: E402

INTERFACE = "Closing"
EVENT = "closing"
#: The incident lane a Done question that no comment can carry is recorded on
#: (r37): `items_of` lists it, so the owner is told instead of asked a shorter
#: question.
PAGE_INCIDENT_LANE = "owner-channel"
STATES = ("receipts_waiting", "ambiguous", "unreadable", "verdict_waiting",
          "completion_waiting", "record_refused", "record_issued", "asked",
          "withdrawn", "done", "named")


class ClosingRefused(RuntimeError):
    """One named refusal of one ticket's step; the tick records its code."""

    def __init__(self, call, code, detail=None):
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, self.call, code,
                                                  ": " + detail if detail else ""))


def _target(governor, ticket):
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and \
                str(document.get("tracker_ticket")) == str(ticket):
            return document
    return None


def _tickets(governor):
    """`(key, state)` for the tickets with a branch; landed is read per ticket."""
    conn = governor.store().connection()
    try:
        rows = conn.execute("SELECT key, state FROM tickets WHERE branch IS NOT "
                            "NULL ORDER BY key").fetchall()
    except Exception:                          # noqa: BLE001 - no table, none
        return []
    return [(str(row["key"]), str(row["state"] or "")) for row in rows]


def _items(governor, ticket):
    body = governor.tracker.read_ticket(ticket).body
    parsed = closure_record.parse_acceptance(body)
    if not parsed.get("ok"):
        raise ClosingRefused("items",
                             parsed.get("code") or "acceptance_text_missing",
                             parsed.get("detail"))
    return list(parsed.get("items") or ()), body


def _rule_words(governor, ruling_id):
    """The owner's words, through the closure's own reader."""
    import definitional
    return definitional.Definitional(governor.register()).acceptance_text(
        ruling_id)


def _sprint(governor, ticket):
    """The sprint the ticket's own record names, never a child session's.

    The ticket's own run (the `runs` row the start bound to it) names the
    session that worked on it; that session must be a root (`parent_sid IS
    NULL`). A lane's root session answers only when the ticket has no run of its
    own, and a child session — a subagent, a later sprint's helper — never does.
    """
    conn = governor.store().connection()
    try:
        row = conn.execute(
            "SELECT s.sprint FROM runs r JOIN sessions s ON s.sid=r.session_id "
            "WHERE r.ticket_key=? AND s.parent_sid IS NULL AND s.sprint IS NOT "
            "NULL AND s.sprint<>'' ORDER BY r.rowid DESC LIMIT 1",
            (str(ticket),)).fetchone()
        if row is not None:
            return str(row["sprint"] or "")
    except Exception:                          # noqa: BLE001 - no run, no sprint
        pass
    target = _target(governor, ticket)
    lane = (target or {}).get("lane")
    if not lane:
        return ""
    try:
        row = conn.execute("SELECT sprint FROM sessions WHERE lane=? AND sprint "
                           "IS NOT NULL AND sprint<>'' AND parent_sid IS NULL "
                           "ORDER BY rowid DESC LIMIT 1",
                           (str(lane),)).fetchone()
    except Exception:                          # noqa: BLE001 - no session, no sprint
        return ""
    return str(row["sprint"] or "") if row is not None else ""


def _gate(governor):
    owner = _owner_account(governor)
    return done_ask.DoneGate(
        governor.store(), governor.tracker, governor.register(),
        writer=governor.writer(), owner_account=owner,
        records=closure_record.ClosureRecord(governor.store(), governor.tracker,
                                             governor.register()))


def _owner_account(governor):
    try:
        import owner_channel
        tracker_owner, _code, _kind, _host = owner_channel.accounts(governor)
        return tracker_owner or None
    except Exception:                          # noqa: BLE001 - no name, no owner
        return None


def _grant(governor, ticket, record_hash):
    """This record's grant: live, or the one our own close already spent.

    A kill between the spend and the transition leaves the grant consumed by
    this close's own act; `DoneGate._spend_grant` lets that act go on, so the
    grant is handed back here rather than read as "no answer" and re-asked.
    """
    register = governor.register()
    occurrence = _open_occurrence(governor, ticket, record_hash)
    if occurrence is None:
        return None                        # no open question: no grant to use
    scope = done_ask.grant_scope(ticket, record_hash, occurrence)
    action = "done:%s:%s" % (ticket, record_hash[:12])
    try:
        return register.require_grant(scope)
    except Exception as exc:                   # noqa: BLE001 - no live grant
        if getattr(exc, "code", "") != ifc.GRANT_CONSUMED:
            return None
        try:
            row = register.connection().execute(
                "SELECT id, action_id FROM grants WHERE scope=? AND "
                "consumed_at IS NOT NULL", (scope,)).fetchone()
            if row is not None and str(row["action_id"]) == action:
                return register.grant(row["id"])
        except Exception:                      # noqa: BLE001 - unreadable
            return None
        return None


def _state(governor, ticket, landed, at):
    """One ticket's next step, in order; the first unfinished state is the answer."""
    items, body = _items(governor, ticket)
    ruling = owner_rule.for_ticket(governor, ticket, items)
    if ruling.get("state") == "unreadable":
        return {"ticket": ticket, "state": "unreadable",
                "code": ruling.get("code"),
                "missing": [ruling.get("detail")],
                "owed_by": "the register"}
    if ruling.get("state") == "ambiguous":
        return {"ticket": ticket, "state": "ambiguous", "code": "ambiguous",
                "missing": [ruling.get("detail")], "owed_by": "the owner",
                "ids": list(ruling.get("ids") or ())}
    if ruling.get("state") == "found":
        ruling_id = ruling["ruling_id"]
        words = _rule_words(governor, ruling_id)
    else:
        ruling_id = owner_rule.NONE
        words = ""
    # the record this ticket already had: if its facts moved (the text, the
    # verdict, a rule that appeared), its ask is withdrawn before anything is
    # issued for a new one — never answered, never left standing
    try:
        current = _gate(governor).record(ticket)
        fresh, why = _fresh(governor, current, body, words)
    except Exception:                          # noqa: BLE001 - no record, none
        current, fresh, why = None, True, ""
    if current is not None and not fresh:
        stale = _withdraw(governor, ticket, current, str(why)[:200],
                          mine=True)
        if stale:
            # CLO-1 R11 (S4-O10): the record is cleared too. A withdrawn ask
            # beside a record that is still current is a stale record the next
            # reader would take for the ticket's; the clear is the store's own
            # function and its refusal is this ticket's row, never a silent skip.
            try:
                import closure_store as closure_store_module
                store = closure_store_module.ClosureStore(
                    governor.store().connection())
                store.clear_record(
                    governor.store().connection(), ticket,
                    "the record's facts moved: %s" % (str(why)[:200],),
                    store.revision(governor.store().connection(), ticket),
                    cleared_by="governor", at=clock.now(at))
            except Exception as exc:           # noqa: BLE001 - named, not skipped
                return {"ticket": ticket, "state": "named",
                        "code": getattr(exc, "code", None) or type(exc).__name__,
                        "missing": ["the stale record is not cleared: %s"
                                    % (str(exc)[:200],)],
                        "record": current.record_hash, "withdrawn": stale,
                        "owed_by": "the closure store"}
            return {"ticket": ticket, "state": "withdrawn",
                    "record": current.record_hash,
                    "missing": [str(why)[:300]], "withdrawn": stale,
                    "cleared": True,
                    "owed_by": "a new question"}
    try:
        answer, why = item_receipts.items_for(governor, ticket, rule=words)
    except Exception as exc:                   # noqa: BLE001 - named, not a guess
        return {"ticket": ticket, "state": "named",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "missing": [str(exc)[:300]], "owed_by": "the item receipts"}
    missing = [one for one in (answer or {}).get("items", ())
               if one.get("problem") or not one.get("receipt")]
    if why or missing:
        try:
            issued, why2 = item_receipts.issue(governor, ticket, at=at,
                                               rule=words)
        except Exception as exc:               # noqa: BLE001 - named, not a stop
            return {"ticket": ticket, "state": "receipts_waiting",
                    "code": getattr(exc, "code", None) or type(exc).__name__,
                    "missing": [str(exc)[:300]],
                    "owed_by": "the item receipts"}
        return {"ticket": ticket, "state": "receipts_waiting",
                "missing": [one.get("item") for one in missing] or [why],
                "owed_by": "the lane's item receipts",
                "issued": (issued or {}).get("issued")}
    sprint = _sprint(governor, ticket)
    if not sprint:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["the ticket's sprint"], "owed_by": "the sprint"}
    try:
        verdict = closure_verdict.assess_sprint(governor.store().connection(),
                                                sprint)
    except closure_verdict.VerdictRefused as exc:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "code": exc.code, "detail": str(exc.detail or "")[:300]}
    if not verdict.usable:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "detail": "the verdict does not close"}
    records = closure_record.ClosureRecord(governor.store(), governor.tracker,
                                           governor.register())
    try:
        issued = records.issue(ticket, str(landed.get("head") or ""),
                               str(landed.get("tree") or ""), ruling_id,
                               sprint=sprint,
                               residual=_residual(governor, str(landed.get("head") or "")),
                               at=clock.now(at))
    except closure_record.RecordRefused as exc:
        return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                "missing": [getattr(exc, "detail", "") or exc.code],
                "owed_by": "the record's own inputs"}
    except Exception as exc:                   # noqa: BLE001 - this ticket's row
        return {"ticket": ticket, "state": "record_refused",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "missing": [str(getattr(exc, "detail", "") or exc)[:300]],
                "owed_by": "the record's own inputs"}
    record = _gate(governor).record(ticket) or issued.record
    stale = _withdraw(governor, ticket, record,
                      "the ticket's record moved: a new record asks again")
    if stale:
        return {"ticket": ticket, "state": "withdrawn",
                "record": record.record_hash, "withdrawn": stale,
                "missing": ["the question's record is no longer the ticket's"],
                "owed_by": "a new question"}
    if _completion(governor, ticket) is None:
        return {"ticket": ticket, "state": "completion_waiting",
                "missing": ["the lane's completion read-back"],
                "owed_by": "dispatch.ask_done"}
    grant = _grant(governor, ticket, record.record_hash)
    if grant is not None:
        try:
            git, options = _residual_options(governor, ticket,
                                             record.landed_commit)
            closed = _gate(governor).close(
                [ticket], str(getattr(grant, "source_id", "") or ""),
                ruling_id=ruling_id, git=git,
                merged_pr=_merged_pr(governor, ticket),
                residual_options=dict(options,
                                      landed_commit=record.landed_commit))
        except done_ask.DoneRefused as exc:
            if exc.code == done_ask.OWNER_SPOKE_AGAIN:
                # the owner's newest word is not the line: the close is named and
                # the owner is told once (READ7-C F1)
                _page_owner_spoke(governor, ticket, exc, None, at)
                return {"ticket": ticket, "state": "record_refused",
                        "code": exc.code, "record": record.record_hash,
                        "missing": [str(exc.detail or "")[:300]],
                        "owed_by": "the owner's newest word"}
            if exc.code in (done_ask.RECORD_STALE, done_ask.VERDICT_NOT_USABLE):
                # the owner's line was for a record that is no longer the one
                # this ticket closes on: its ask is withdrawn, never closed
                withdrawn = _withdraw(governor, ticket, record,
                                      "the record it asked about is no longer "
                                      "current (%s)" % (exc.code,))
                return {"ticket": ticket, "state": "withdrawn", "code": exc.code,
                        "record": record.record_hash,
                        "missing": [str(exc.detail or "")[:300]],
                        "withdrawn": withdrawn, "owed_by": "a new question"}
            return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                    "missing": [str(exc.detail or "")[:300]],
                    "owed_by": "the close's own facts"}
        state = governor.store().current_state(governor.store().connection(),
                                               "ticket", ticket)
        if state != "DONE":
            return {"ticket": ticket, "state": "record_refused",
                    "code": str(getattr(closed, "state", "") or "not_confirmed"),
                    "record": record.record_hash,
                    "missing": [str(getattr(closed, "why", "") or
                                    "the close did not confirm")[:300]],
                    "owed_by": "the Done transition"}
        return {"ticket": ticket, "state": "done" if state == "DONE" else "asked",
                "record": record.record_hash, "grant": grant.grant_id,
                "status": state,
                "missing": [] if state == "DONE" else ["the Done transition"]}
    open_now = _open_occurrence(governor, ticket, record.record_hash)
    if open_now is not None:
        return {"ticket": ticket, "state": "asked", "record": record.record_hash,
                "ask": "open", "occurrence": open_now,
                "missing": ["the owner's DONE line"], "owed_by": "the owner"}
    page = _page(governor, ticket, record)
    if not page:
        return {"ticket": ticket, "state": "named", "code": "page_refused",
                "record": record.record_hash,
                "missing": ["the question could not be stated from current "
                            "facts: no page"], "owed_by": "the record's facts",
                "withdrawn": stale}
    git, options = _residual_options(governor, ticket, record.landed_commit)
    try:
        asked = _gate(governor).ask(
            [ticket], ruling_id=ruling_id, git=git,
            residual_options=dict(options, landed_commit=record.landed_commit),
            text=page)
    except done_ask.DoneRefused as exc:
        return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                "missing": [str(exc.detail or "")[:300]],
                "owed_by": "the ask's own facts"}
    except Exception as exc:                   # noqa: BLE001 - this ticket's row
        return {"ticket": ticket, "state": "record_refused",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "missing": [str(getattr(exc, "detail", "") or exc)[:300]],
                "owed_by": "the ask's own facts"}
    return {"ticket": ticket, "state": "asked", "record": record.record_hash,
            "ask": getattr(asked, "state", None),
            "missing": ["the owner's DONE line"], "owed_by": "the owner"}


def _residual(governor, landed_commit):
    """P03's own check, bound to this store and this landed commit.

    `ClosureRecord.issue` calls a residual source with `(conn, ticket)`; P03's
    `check` wants the store's path, the landed commit and its two reads. Closing
    binds them here: the branch's containment and the runs of the landed commit
    are read from the code host (this build has no lane worktree, so the
    platform's own head and compare answer the branch question), and the store's
    own sources — incidents, leases, remote writes, restore, findings — are read
    by `check` itself. No P03 in the tree is `None`, and the record refuses: a
    close never rests on a list the closer made (CLO-3).
    """
    try:
        import closure_residual
        from done_ask import _store_path
    except ImportError:
        return None
    checker = getattr(closure_residual, "check", None)
    if not callable(checker):
        return None
    conn = governor.store().connection()
    path = _store_path(conn) or str(getattr(governor.store(), "path", "") or "")
    host = getattr(governor, "code_host", None)

    def read_runs(ticket):
        return _read_runs(closure_residual, host, _repo_of(governor, ticket),
                          landed_commit)

    def source(conn_one, ticket):
        try:
            _target_of(governor, ticket)
        except _TargetRefused as exc:
            raise closure_residual.ResidualRefused(
                "check", exc.code or "sources_not_given", exc.detail) from None
        answer = checker(
            conn_one, ticket, path, landed_commit, host=host,
            run_repo=_repo_of(governor, ticket),
            read_branch=lambda: _branch_state(
                closure_residual, conn, host, governor, ticket),
            read_runs=lambda: read_runs(ticket))
        # P03 answers with its own Result; `ClosureRecord.issue` reads rows, so
        # the residuals travel as rows and the counts travel beside them
        return {"ok": True,
                "counts": dict(getattr(answer, "counts", {}) or {}),
                "rows": [{"kind": one.kind, "what": one.what,
                          "owner_ticket": one.owner, "owned": one.owned,
                          "detail": one.detail}
                         for one in getattr(answer, "residuals", ())]}
    return source


def _stated_absent(exc):
    """Is this refusal the platform's own "there is no such branch"?

    The same class is reachable as `bar.hosts` and as `hosts` (the adapters and
    the fixtures import it by different names), and one module object's
    `NotThere` is not the other's: both names are checked, whichever the host
    was built from.
    """
    if getattr(exc, "code", None) == ifc.BRANCH_MISSING:
        return True
    for name in ("bar.hosts", "hosts"):
        module = sys.modules.get(name)
        if module is None:
            continue
        klass = getattr(module, "NotThere", None)
        if klass is not None and isinstance(exc, klass):
            return True
    return False


def _target_of(governor, ticket):
    """The ticket's own target, by name; no target is a refusal, never the first."""
    import at_receipts
    target, why = at_receipts.target_for(governor, str(ticket))
    if why is not None:
        raise _TargetRefused(str(why.get("code") or "sources_not_given"),
                             str(why.get("detail") or why.get("text") or ""))
    return target


class _TargetRefused(RuntimeError):
    """The ticket has no one target of its own (a named refusal)."""

    def __init__(self, code, detail=""):
        self.code = str(code)
        self.detail = str(detail)
        super().__init__("%s: %s" % (self.code, self.detail))


def _local_state(governor, target):
    """`(head, dirty)` from the lane's own folder, or `(None, False)` without one."""
    lane = str(getattr(target, "lane", "") or "")
    if not lane:
        return None, False
    try:
        import lane_workspace
        path = lane_workspace.folder_of(governor, lane).get("path")
    except Exception:                          # noqa: BLE001 - no workspace
        return None, False
    if not path or not os.path.isdir(str(path)):
        return None, False
    try:
        head = lane_workspace.git(["rev-parse", "HEAD"], path)
        status = lane_workspace.git(["status", "--porcelain"], path)
    except Exception:                          # noqa: BLE001 - not readable
        return None, False
    if getattr(head, "returncode", 1) != 0:
        return None, False
    text = str(getattr(head, "stdout", "") or "").strip()
    if not text:
        return None, False
    dirty = bool(str(getattr(status, "stdout", "") or "").strip())
    return text, dirty


def _read_runs(module, host, repo, landed_commit):
    """The landed commit's runs, each read back by id (the list carries no jobs)."""
    if host is None or not repo:
        raise module.ResidualRefused(
            "check", "sources_not_given",
            "no code host or no repository: the landed commit's runs are not "
            "read")
    listed = list(host.runs_for_commit(repo, landed_commit))
    out = []
    for one in listed:
        try:
            out.append(host.read_run(str(getattr(one, "run_id", ""))))
        except Exception:                      # noqa: BLE001 - the list entry
            out.append(one)
    return out


def _full(host, governor, rev):
    """The full commit a (possibly short) revision names, or "" when not proved.

    Bitbucket states `source.commit.hash` in twelve characters and GitHub in
    forty; J-a's reader asks the host and then the checkout, and a revision
    neither proves is not a commit (`item_receipts._full_commit`).
    """
    try:
        full, _why = item_receipts._full_commit(host, governor, str(rev or ""))
    except Exception:                          # noqa: BLE001 - not proved
        return ""
    return str(full or "")


def _merged(view):
    """Is the pull request merged, in the host's own word (GitHub vs Bitbucket)?"""
    if view is None:
        return False
    try:
        import pr_words
        return pr_words.is_merged(getattr(view, "state", ""))
    except Exception:                          # noqa: BLE001 - no words, no merge
        return False


def _known(host, rev):
    """Does the host hold this commit? A refusal is "not known", never "landed"."""
    handler = getattr(host, "commit_of", None)
    if not callable(handler):
        return True                        # a host that cannot be asked is not proof
    try:
        full = handler(str(rev))
    except Exception:                      # noqa: BLE001 - not known
        return False
    return isinstance(full, str) and bool(full.strip())


def _contained(host, base, rev):
    """Does the base's head contain `rev`? An answer the host cannot give is no."""
    try:
        return getattr(host.compare(base, rev), "ahead", None) == 0
    except Exception:                          # noqa: BLE001 - not read
        return False


def _branch_state(module, conn, host, governor, ticket):
    """The branch question, with a branch the platform deleted after the merge.

    A merged PR states its own head; a branch the host says is *absent* (a
    stated 404, never another failure) therefore answers the branch question
    for a merged PR -- but only the head that equals the PR's own head, or one
    the base already contains: a lane's folder holding a later commit is not
    landed, and the commit the host does not know is a named residual. Where
    the branch stands, the landed commit containing it is the test; a squash
    merge leaves it at the PR's head with `compare` ahead, so "the branch head
    is the merged PR's head" (both in full, Bitbucket states twelve) is
    contained too. A commit pushed after the merge is neither. The lane's own
    folder, where it stands, gives the local head and the dirt.
    """
    row = conn.execute("SELECT branch FROM tickets WHERE key=?",
                       (str(ticket),)).fetchone()
    branch = str(row["branch"] or "") if row is not None else ""
    target = _target_of(governor, ticket)
    base = str(getattr(target, "base_ref", "") or "")
    if not branch or host is None:
        raise module.ResidualRefused(
            "check", "sources_not_given",
            "no branch or no code host: the branch is not read")
    pr = _merged_pr(governor, ticket)
    merged = _merged(pr)
    pr_head = _full(host, governor, getattr(pr, "head_sha", "")) if pr else ""
    local, dirty = _local_state(governor, target)
    try:
        remote = host.read_head(branch)
    except ifc.InterfaceRefused as exc:
        if not _stated_absent(exc) or not merged:
            raise module.ResidualRefused(
                "check", "sources_not_given" if _stated_absent(exc)
                else "sources_incomplete",
                "the branch %r is %s and the pull request is %s"
                % (branch, getattr(exc, "code", "unreadable"),
                   "merged" if merged else "not merged")) from None
        # the branch went with the merge: the PR's own head is what landed, and
        # a local head that is not that head (or in the base) is not landed
        if local:
            landed_local = (bool(pr_head) and local == pr_head) or (
                _known(host, local) and _contained(host, base, local))
            return module.BranchState(head=str(local), remote="",
                                      dirty=bool(dirty),
                                      local_landed=landed_local,
                                      remote_landed=True)
        return module.BranchState(head=str(pr_head), remote="", dirty=False,
                                  local_landed=bool(pr_head),
                                  remote_landed=bool(pr_head))
    heard = _full(host, governor, remote) or str(remote)
    contained = _contained(host, base, branch)
    if not contained and merged and pr_head and heard == pr_head:
        contained = True                   # a squash or a rebase: the PR head
    if local:
        local_contained = (bool(pr_head) and local == pr_head) or (
            _known(host, local) and _contained(host, base, local))
    else:
        local_contained = contained
    return module.BranchState(head=str(local or heard), remote=heard,
                              dirty=bool(dirty), local_landed=local_contained,
                              remote_landed=contained)


def _residual_options(governor, ticket, landed_commit):
    """The reads P03 asks of a close: the branch and the landed commit's runs."""
    import closure_residual
    host = getattr(governor, "code_host", None)
    conn = governor.store().connection()
    try:
        repo = _repo_of(governor, ticket)
    except _TargetRefused:
        repo = ""

    def git():
        return _branch_state(closure_residual, conn, host, governor, ticket)

    def read_runs():
        return _read_runs(closure_residual, host, repo, landed_commit)
    return git, {"host": host, "run_repo": repo, "read_runs": read_runs}


def _repo_of(governor, ticket):
    """The ticket's own target's repository (`owner/name`), or a named refusal."""
    return str(_target_of(governor, ticket).repo)


def _merged_pr(governor, ticket):
    """The ticket's pull request as the code host states it now, or None."""
    conn = governor.store().connection()
    row = conn.execute("SELECT pr_number FROM tickets WHERE key=?",
                       (str(ticket),)).fetchone()
    host = getattr(governor, "code_host", None)
    if row is None or row["pr_number"] is None or host is None:
        return None
    try:
        view = host.pr_state(int(row["pr_number"]))
    except Exception:                          # noqa: BLE001 - not read
        return None
    # Bitbucket states the merge and the head in twelve characters: the record
    # carries the full commit, so the comparison is made in full
    merge = _full(host, governor, getattr(view, "merge_sha", ""))
    head = _full(host, governor, getattr(view, "head_sha", ""))
    if merge or head:
        import dataclasses
        view = dataclasses.replace(view, merge_sha=merge or None,
                                   head_sha=head or view.head_sha)
    return view


def _open_occurrence(governor, ticket, record_hash):
    """The occurrence of this record's open ask, or None when none is open.

    A grant answers one question: the one that was open when the owner wrote.
    After a withdrawal no question is open, so the same record's grant from
    before must not close it; the next tick asks again, with a new occurrence.
    """
    for ask in reversed(_open_asks(governor, ticket)):
        if str(ask.get("record_hash") or "") == str(record_hash):
            return int(ask.get("occurrence") or 1)
    return None


def _page_owner_spoke(governor, ticket, exc, report, at):
    """One page per newest word: the owner sees why the Done did not land."""
    page = getattr(governor, "_page", None)
    if not callable(page):
        return None
    try:
        import pages
        digest = pages.digest_of([("ticket", str(ticket)),
                                  ("why", str(getattr(exc, "detail", ""))[:120])])
        return page("owner_spoke_again", digest,
                    "The Done for %s did not land: %s. The owner's newest word "
                    "is not the DONE line; write the line again on this ticket "
                    "to close it." % (ticket, str(getattr(exc, "detail", ""))[:200]),
                    report, at=at)
    except Exception:                          # noqa: BLE001 - the page is best
        return None


def _completion(governor, ticket):
    """`dispatch.ask_done`'s newest row for the ticket, open, or None.

    The lane's completion read-back is the condition for closing to begin; it is
    never a question to the owner (the lead's OPS-B 12).
    """
    conn = governor.store().connection()
    try:
        rows = conn.execute("SELECT payload FROM events WHERE entity_type="
                            "'done_ask' AND entity_id=? ORDER BY seq DESC",
                            (str(ticket),)).fetchall()
    except Exception:                          # noqa: BLE001 - no store, no row
        return None
    for row in rows:
        try:
            body = __import__("json").loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        if str(body.get("state") or "") == "open":
            return body
        return None                        # withdrawn or answered: no condition
    return None


def _fresh(governor, record, body, rule):
    """`(True, "")` or `(False, why)`: the record is still the ticket's record."""
    if record is None:
        return True, ""
    import closure_record
    import closure_verdict
    try:
        verdict = closure_verdict.assess(governor.store().connection(),
                                         record.verdict_id)
        latest = closure_verdict.latest_verdict(governor.store().connection(),
                                                verdict.sprint)
    except Exception as exc:                   # noqa: BLE001 - not read
        return True, ""                        # the verdict reader names it
    if (not verdict.usable or latest is None
            or latest["id"] != record.verdict_id):
        return False, "the record's verdict no longer closes"
    return closure_record.is_current(record, body, verdict, rule=rule,
                                     conn=governor.store().connection())


def _page(governor, ticket, record):
    """The one question's text, from the owner channel's own pure reader."""
    try:
        import owner_channel
        text, why = owner_channel.done_page_or_why(governor, ticket, record)
    except Exception:                          # noqa: BLE001 - no page, no ask
        return ""
    if why:
        # r37: a question the tracker cannot carry is not shortened -- the ask
        # is refused by name and one incident is opened so the owner is told
        _page_incident(governor, ticket, why)
        return ""
    # r38: the question fits again -- this ticket's page incident is closed, so
    # it does not outlive the page it was opened for
    _page_clear(governor, ticket)
    return text


def _page_incident(governor, ticket, why):
    """One incident for a question no tracker comment can hold (r37).

    `open_incident` answers the row already open on this lane and target, so a
    second tick under the same too-long page writes nothing.
    """
    import incidents_store
    store = governor.store()
    conn = store.connection()
    identifier = "done_page:%s:%s" % (ticket, why)
    try:
        with store.unit(conn):
            incidents_store.open_incident(
                conn, identifier, PAGE_INCIDENT_LANE, str(ticket), [why])
    except Exception:                          # noqa: BLE001 - the no-page stands
        return None
    return identifier


def _page_clear(governor, ticket):
    """Close this ticket's page incident: the question fits now (r38)."""
    import incidents_store
    store = governor.store()
    conn = store.connection()
    try:
        rows = [one for one in incidents_store.open_incidents(conn)
                if str(one.get("lane")) == PAGE_INCIDENT_LANE
                and str(one.get("target")) == str(ticket)]
    except Exception:                          # noqa: BLE001 - nothing to close
        return 0
    closed = 0
    for row in rows:
        try:
            with store.unit(conn):
                incidents_store.close_incident(
                    conn, str(row.get("id")), "the question fits again",
                    "closing:done_page")
        except Exception:                      # noqa: BLE001 - stays open, named
            continue
        closed += 1
    return closed


def _open_asks(governor, ticket):
    """The DoneGate's newest row per open ask for this ticket."""
    conn = governor.store().connection()
    newest = {}
    for row in conn.execute("SELECT payload FROM events WHERE entity_type="
                            "'done_ask_gate' AND entity_id=? ORDER BY seq",
                            (str(ticket),)):
        try:
            body = __import__("json").loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or not body.get("comment_id"):
            continue
        newest[str(body.get("question") or "")] = body
    return [one for one in newest.values()
            if str(one.get("state") or "open") == "open"]


def _withdraw(governor, ticket, record, reason, mine=False):
    """Withdraw the open asks this record did not make (or its own, when stale)."""
    gate = _gate(governor)
    done = []
    for ask in _open_asks(governor, ticket):
        same = str(ask.get("record_hash") or "") == record.record_hash
        if same != bool(mine):
            continue
        one = done_ask.Ask(rows=[{"ticket": ticket,
                                  "record_hash": str(ask.get("record_hash")),
                                  "intent_key": str(ask.get("question")),
                                  "comment_id": str(ask.get("comment_id")),
                                  "state": "CONFIRMED"}])
        try:
            answered = gate.withdraw(one, reason)
        except done_ask.DoneRefused as exc:
            done.append({"state": "refused", "code": exc.code})
            continue
        _mark_withdrawn(governor, ticket, ask, reason)
        done.append({"state": answered.get("state"),
                     "record": ask.get("record_hash")})
    return done


def _mark_withdrawn(governor, ticket, ask, reason):
    """The ask's own row says withdrawn, so no answer is read after it."""
    store = governor.store()
    conn = store.connection()
    question = str(ask.get("question"))
    revision = store.current_revision(conn, "done_ask_gate", str(ticket))
    try:
        store.append(conn, ifc.Event(
            event_id="done_ask_gate:%s:withdrawn:%s"
                     % (ticket, str(ask.get("record_hash"))[:12]),
            kind="decision", entity_type="done_ask_gate",
            entity_id=str(ticket), at=clock.now(),
            ticket_key=str(ticket),
            payload={"state": "withdrawn", "ticket": str(ticket),
                     "record_hash": str(ask.get("record_hash")),
                     "occurrence": int(ask.get("occurrence") or 1),
                     "question": question,
                     "comment_id": str(ask.get("comment_id") or ""),
                     "why": reason}), revision)
    except ifc.InterfaceRefused as exc:
        if getattr(exc, "code", None) != "duplicate_event":
            raise


def stage(governor, report=None, at=None):
    """The tick's one call: one step per landed ticket, each a named state."""
    at = at or governor.now()
    rows = []
    for ticket, state in _tickets(governor):
        if state == "DONE":
            # a closed ticket is read once and not worked through again
            body = {"ticket": ticket, "state": "done", "already": True,
                    "reads": ["ticket"]}
            rows.append(body)
            _record_state(governor, body, at)
            continue
        landed, why = item_receipts.landed(governor, ticket, at=at,
                                           started=item_receipts.started_lanes(
                                               report))
        if why is not None:
            code = str((why or {}).get("code") or "")
            if code == "not_landed":
                continue                   # not landed: not in the set
            body = {"ticket": ticket, "state": "named",
                    "code": code or "unknown",
                    "missing": [str((why or {}).get("detail") or "")[:300]],
                    "owed_by": "the landed read"}
            rows.append(body)
            _record_state(governor, body, at)
            continue
        body = _state(governor, ticket, landed, at)
        rows.append(body)
        _record_state(governor, body, at)
    overall = "ok"
    for name in ("named", "unreadable", "ambiguous", "receipts_waiting",
                 "verdict_waiting", "completion_waiting", "record_refused",
                 "withdrawn"):
        if any(one.get("state") == name for one in rows):
            overall = name
            break
    else:
        if rows and all(one.get("state") == "done" for one in rows):
            overall = "done"
        elif rows:
            overall = "asked"
    if report is not None:
        report.closing = {"state": overall, "tickets": rows, "at": at}
    return {"state": overall, "tickets": rows, "at": at}


def _record_state(governor, body, at):
    """One `closing` event per ticket per change; the newest is the status row."""
    conn = governor.store().connection()
    entity = str(body.get("ticket"))
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (EVENT, entity)).fetchone()
    if row is not None:
        try:
            last = __import__("json").loads(row["payload"] or "{}")
        except ValueError:
            last = {}
        if isinstance(last, dict) and all(last.get(key) == body.get(key)
                                          for key in ("state", "code", "missing")):
            return None
    store = governor.store()
    revision = store.current_revision(conn, EVENT, entity)
    store.append(conn, ifc.Event(
        event_id="%s:%s:%s" % (EVENT, entity, revision + 1), kind="decision",
        entity_type=EVENT, entity_id=entity, at=at,
        payload=dict(body, at=at)), revision)
    return body
