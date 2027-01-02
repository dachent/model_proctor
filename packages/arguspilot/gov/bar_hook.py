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
from it but names, refs, the account and the registered sprint branch. Each tick
the hook does the drift read (pages through `gov/pages`, once per condition), one
decide per open PR — for a PR into `main`, the sprint's admission through
`bar/admission.check` and the A/B verdict the store states — the ticket's open
council findings listed on the PR as information (COU-4: they never withhold,
grant or withdraw an approval), the approval through the governor's
`RemoteWriter` and gate, the revocation of every approval of ours whose decision
now refuses (on another head or on this one), and the page for a PR merged at a
head this hook never evaluated. A revoke that did not answer is kept and retried
until the host shows it gone.
"""
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
_CORE = os.path.join(_REPO, "core")
_BAR = os.path.join(_PKG, "bar")
for _path in (_CORE, _BAR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import pr_words  # noqa: E402

INTERFACE = "BarHook"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ()
STATE_NAME = "bar-drift.json"
OUTCOMES_NAME = "bar-outcomes.jsonl"
LISTS = ("agent", "owner", "governor")
import re  # noqa: E402  (the hook's own name patterns)
KEY_HEAD = re.compile(r"([0-9a-f]{40})")
#: J-c's scope codes as the bar's own reasons: one code, one sentence, the
#: module's name kept so a reader can find the rule that made it.
_SCOPE_CODES = {
    "scope_outside": "scope_outside",
    "scope_ruling_missing": "scope_ruling_missing",
    "directive_unwritten": "directive_unwritten",
    "change_unknown": "change_unknown",
    "go_held": "go_held",
    "go_untracked": "go_untracked",
    "scope_not_newest": "scope_not_newest",
    "scope_not_owner": "scope_not_owner",
    "scope_order_unknown": "scope_order_unknown",
    "scope_withdrawn": "scope_withdrawn",
    "schema_refused": "scope_register_unread",
}


def _page_key(code, thing):
    """A page's key: the condition, the thing it is about, and nothing else.

    `pages.page` hands this to `RemoteWriter.begin`, which refuses anything that
    is not a `bvh:` intent id (INTENT_KEY_REQUIRED). The diagnostic text is not
    part of it: the same failure described by an exit code read from a handle and
    by the report's own inferred verdict is one condition about one thing, and it
    must be one page (decision D).
    """
    import hashlib
    digest = hashlib.sha256(("%s|%s" % (code, thing)).encode("utf-8"))
    return "bvh:page:bar:%s:%s" % (code, digest.hexdigest()[:16])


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
                 reports=None, conn=None, ledger=None, train=None,
                 verdict=None, registered_branch="", path_classes=None,
                 tickets=None, checkout=None, lanes=None, repository=""):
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
        self.conn = conn
        self.ledger = ledger
        self.train = train
        self.verdict = verdict
        self.registered_branch = str(registered_branch or "")
        self.path_classes = path_classes
        self.tickets = tuple(str(one) for one in (tickets or ()) if one)
        #: W-2: the lane's branch -> its ticket, from the governor's targets, so
        #: a head whose texts name no ticket is judged by its lane's ticket.
        self.lanes = dict(lanes or {})
        self.checkout = checkout
        #: F-1: the repository the governor names. The gated host the tick hands
        #: in has no `.repo` (its surface is the frozen interface plus BESIDE),
        #: so the hook is told the repository rather than reading it there.
        self.repository = str(repository or "")
        #: The tick's own moment (AUT-1#2's expiry is read against it).
        self.at = None
        self._seen = []
        self.pending_revokes = []
        #: MRG-4: (number, head) -> the grant ids an approval of ours relied on,
        #: and whether the register has ended them (`{"grants": [...], "ended":
        #: bool}`). Only a typed grant for merging the ticket is such a grant.
        self.reliance = {}
        #: AUT-1#2: (number, head) -> the merge grant this head's approval spent,
        #: written BEFORE the spend so a crash between the spend and the send
        #: still names its grant on the next tick (MRG-4's `reliance` is the
        #: ticket's grants and is not reused for this).
        self.merge_grants = {}
        self.evaluated = {}
        #: MRG-3: per base, the instant this hook began watching it (written on
        #: the first read and never re-taken) and the newest merge the last
        #: completed read compared; and every PR number the train's own record
        #: said it landed, so a landed merge is never paged as an outside one.
        self._merged_from = {}
        self._merged_through = {}
        self._landed = set()
        #: MRG-3 (decision C): the members of a record the train has not settled
        #: (a merge without its read-back): the train's own, named as waiting.
        self._waiting = set()
        #: True while this base's records cannot be read: nothing is known about
        #: what the train merged, so no merge is paged as an outside one.
        self._own_unread = False
        #: The train's own conditions as the last run's end stated them: a
        #: started or still-running run is no evidence that the lease is free,
        #: so they are carried until a run gets past them (decision A #5).
        self._train_conditions = []
        self._train_verdict = False
        #: Decision A #4: the pages the writer refused, by key -- condition,
        #: subject, text, thing and episode -- kept in one save and tried again
        #: on every later tick until they stand, then removed.
        self._owed = {}
        #: r1: the pages this tick could not deliver, named in the tick's report
        #: with the code the page path refused (a page is not silence).
        self.pages_refused = []
        self.last = {}

    # -- the one state file, both bodies ----------------------------------
    def reader(self, read=None):
        """A drift reader restored from this hook's one state file, if any."""
        import drift
        def settings(ref):
            return (read or self.host.read_settings)(ref)
        kwargs = {"read": settings, "expected": self.expected, "page": self.page,
                  "posted": self.posted, "episode": self._episode}
        reader = drift.Reader(**kwargs)
        body = self._read_state()
        if isinstance(body.get("drift"), dict):
            reader.restore(body["drift"])
        return reader

    # -- K1: the episode a bar page belongs to -----------------------------
    def _episode(self, code, thing=None):
        """1 + the times this condition was cured (from the ledger).

        Decision D: a page the bar builds counts its episode per condition **and**
        thing, so one thing's cure is not every page of that code. The drift's
        own reader asks by code alone (its keys carry their own occurrence), and
        keeps the code's count.
        """
        return 1 + self._clears(code, thing)

    def _clears(self, code, thing=None):
        if self.conn is None:
            return 0
        try:
            if thing is None:
                return int(self.conn.execute(
                    "SELECT COUNT(*) FROM events WHERE entity_type='bar_drift' "
                    "AND json_extract(payload, '$.code')=? AND "
                    "json_extract(payload, '$.state')='cleared'",
                    (str(code),)).fetchone()[0])
            return int(self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE entity_type='bar_drift' "
                "AND json_extract(payload, '$.code')=? AND "
                "json_extract(payload, '$.subject')=? AND "
                "json_extract(payload, '$.state')='cleared'",
                (str(code), str(thing))).fetchone()[0])
        except Exception:                          # noqa: BLE001 - no count, one episode
            return 0

    def _clear(self, code, subject):
        """One record: this condition about this thing was cured."""
        if self.conn is None or self.ledger is None:
            return None
        entity = "%s|%s" % (code, subject)
        try:
            import clock
            revision = self.ledger.current_revision(self.conn, "bar_drift",
                                                    entity)
            body = {"code": str(code), "subject": str(subject),
                    "state": "cleared", "episode": self._episode(code,
                                                                 subject)}
            self.ledger.append(self.conn, ifc.Event(
                event_id="bar_drift:%s:cleared:%d" % (entity, revision + 1),
                kind="state", entity_type="bar_drift", entity_id=entity,
                at=clock.now(), payload=body), revision)
            return body
        except Exception:                          # noqa: BLE001 - a memory, not a page
            return None

    def drift(self, reader, now=None, webhook=None, revokes=(), expiring=()):
        # MRG-4: an onboarded ref the bar's own config omits is read all the
        # same, so a drifted branch cannot go unread behind a short list
        import drift as drift_module
        return reader.tick(now=now, webhook=webhook,
                           refs=drift_module.with_expected(self.refs,
                                                           self.expected),
                           revokes=revokes, expiring=expiring)

    def _read_state(self):
        if not self.state_path or not os.path.isfile(self.state_path):
            return {}
        try:
            with open(self.state_path, encoding="utf-8-sig") as handle:
                body = json.load(handle)
        except (OSError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    def _scope_key(self):
        """The digest this hook's own facts belong to.

        The one the train's records folder is filed under for the same body
        (`bar/train.records_home`): a repository and a base, read in one
        spelling. What the governor remembers about landed merges -- `landed`,
        `merged_from`, `merged_through` -- is kept under it, so another
        repository or another base starts empty and a spelling is not a
        repository (the outside reader's defects 2 and 3).
        """
        import train as train_module
        train = self.train if isinstance(self.train, dict) else {}
        return train_module.records_home(train)

    def _save(self, reader=None):
        """Both bodies in one file, written aside and replaced: no half state."""
        if not self.state_path:
            return
        previous = self._read_state().get("bar")
        previous = previous if isinstance(previous, dict) else {}
        # the scopes of every repository this file has seen, and this one's own
        # answer inside it: one repository's facts are not another's to read
        scopes = previous.get("scopes")
        scopes = dict(scopes) if isinstance(scopes, dict) else {}
        scopes[self._scope_key()] = {
            "landed": sorted(int(one) for one in self._landed),
            "merged_from": dict(self._merged_from),
            "merged_through": dict(self._merged_through)}
        body = {"bar": {"pending_revokes": [list(one) for one in
                                            self.pending_revokes],
                        "scopes": scopes,
                        "owed": [dict(row, key=key) for key, row
                                 in sorted(self._owed.items())],
                        "train_conditions": [list(one) for one in
                                             self._train_conditions],
                        "seen": [list(one) for one in
                                 getattr(self, "_seen", []) or []],
                        "evaluated": [[int(number), str(head)] for number, head
                                      in sorted(self.evaluated.items())],
                        "reliance": [[int(number), str(head),
                                      list(row.get("grants") or ()),
                                      bool(row.get("ended"))]
                                     for (number, head), row
                                     in sorted(self.reliance.items())],
                        "merge_grants": [[int(number), str(head), str(grant_id)]
                                         for (number, head), grant_id
                                         in sorted(self.merge_grants.items())]}}
        if reader is not None:
            body["drift"] = reader.snapshot()
        else:
            body["drift"] = self._read_state().get("drift") or {}
        folder = os.path.dirname(os.path.abspath(self.state_path))
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        aside = self.state_path + ".tmp"
        with open(aside, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(body, sort_keys=True))
        os.replace(aside, self.state_path)

    def _load(self):
        body = self._read_state()
        bar = body.get("bar") or {}
        if isinstance(bar, dict):
            self.pending_revokes = [tuple(one) for one in
                                    bar.get("pending_revokes") or ()]
            self._seen = [tuple(one) for one in bar.get("seen") or []]
            self._train_conditions = [tuple(one) for one in
                                      bar.get("train_conditions") or ()]
            owed = {}
            for one in bar.get("owed") or ():
                if not isinstance(one, dict) or not one.get("key"):
                    continue
                owed[str(one["key"])] = {
                    "code": str(one.get("code") or ""),
                    "subject": str(one.get("subject") or ""),
                    "detail": str(one.get("detail") or ""),
                    "thing": str(one.get("thing") or ""),
                    "scope": str(one.get("scope") or ""),
                    "episode": int(one.get("episode") or 1)}
            self._owed = owed
            loaded = {}
            for one in bar.get("evaluated") or ():
                try:
                    loaded[int(one[0])] = str(one[1])
                except (TypeError, ValueError, IndexError):
                    continue
            self.evaluated = loaded
            scopes = bar.get("scopes")
            mine = (scopes or {}).get(self._scope_key()) if isinstance(
                scopes, dict) else None
            mine = mine if isinstance(mine, dict) else {}
            through = mine.get("merged_through")
            if isinstance(through, dict):
                self._merged_through = {str(key): str(value)
                                        for key, value in through.items()
                                        if isinstance(value, str)}
            from_at = mine.get("merged_from")
            if isinstance(from_at, dict):
                self._merged_from = {str(key): str(value)
                                     for key, value in from_at.items()
                                     if isinstance(value, str)}
            for one in mine.get("landed") or ():
                try:
                    self._landed.add(int(one))
                except (TypeError, ValueError):
                    continue
            reliance = {}
            for one in bar.get("reliance") or ():
                try:
                    reliance[(int(one[0]), str(one[1]))] = {
                        "grants": [str(item) for item in (one[2] or ())],
                        "ended": bool(one[3])}
                except (TypeError, ValueError, IndexError):
                    continue
            self.reliance = reliance
            merged = {}
            for one in bar.get("merge_grants") or ():
                try:
                    merged[(int(one[0]), str(one[1]))] = str(one[2])
                except (TypeError, ValueError, IndexError):
                    continue
            self.merge_grants = merged

    # -- one tick ----------------------------------------------------------
    def tick(self, governor=None, report=None, now=None, webhook=None):
        """The whole hook for one tick; the report gets a dict, never a raise."""
        if isinstance(now, str):
            # the tick's own moment, in the stores' spelling: AUT-1#2's expiry
            # and the reliance are read against it; the drift's clock takes a
            # number, and this hook's drift reads the driver's own clock
            self.at = now
            now = None
        out = {"refs": list(self.refs), "prs": [], "revokes": [], "drift": None,
               "refused": None, "prs_unread": None, "train": None,
               "merged": [], "merged_outside": [], "expiry": None,
               "reliance_revoked": []}
        self._paged = []                           # one tick sees its own pages
        try:
            reader = self.reader()
            # MRG-4: the register ends every grant past its expiry, once a tick,
            # before the read: a grant the owner channel wrote with an expiry
            # stops being live here, and the drift call below revokes what relied
            # on it.
            out["expiry"] = self._expire_grants()
            # r20 (2) / r23 (4): the queue is taken here, and it survives a raise
            # inside drift; its own retries run below, whether the drift names
            # them again or not -- a withdrawal whose reason has left drift (the
            # PR closed, the reliance dropped) would otherwise be lost.
            queued = list(self.pending_revokes)
            one = self.drift(reader, now=now, webhook=webhook, revokes=queued)
            self._reader = reader
            out["drift"] = one.as_dict()
            self.pending_revokes = []
            tried = set()
            rest = list(queued)
            while rest:
                number, head, code = rest.pop(0)
                tried.add((int(number), str(head or ""), str(code)))
                try:
                    self._revoke(number, code, out, head)
                except BaseException:
                    # r24: a raise inside one retry keeps it and every retry
                    # after it queued -- the queue is the withdrawal's memory
                    self.pending_revokes.append((int(number), str(head or ""),
                                                 str(code)))
                    self.pending_revokes.extend(rest)
                    raise
            for reason in one.revokes:
                hit = KEY_HEAD.search(str(reason.detail or reason.subject or ""))
                head = hit.group(1) if hit else None
                if (int(reason.subject), str(head or ""),
                        str(reason.code)) in tried:
                    continue
                self._revoke(reason.subject, reason.code, out, head)
            for base in self.bases:
                listed, why = self._open(base)
                if listed is None:
                    out["prs_unread"] = why
                    continue
                for pr in listed:
                    out["prs"].append(self._one(pr, out))
            opened = set(int(one.get("number", 0)) for one in out["prs"])
            # MRG-4: an approval of ours whose grant the register just ended is
            # withdrawn here, after the PR loop, so this tick cannot write the
            # approval it is about to withdraw
            out["reliance_revoked"] = self._expired_reliance(out)
            out["merged"] = self._merged(opened)
            train_reasons = ()
            if self.train is not None:
                out["train"], train_reasons = self._train()
                if getattr(self, "_train_evidence", False):
                    # decision A #5: the end of a run states what the train met;
                    # those are its conditions until another end replaces them
                    met = [(str(one.code), str(one.subject))
                           for one in tuple(train_reasons)]
                    if not self._train_verdict:
                        # a run that died without a verdict cured nothing
                        met += [tuple(one) for one in self._train_conditions
                                if tuple(one) not in met]
                    self._train_conditions = met
                waiting = sorted(int(one) for one in
                                 getattr(self, "_waiting", ()) or ())
                if waiting and isinstance(out["train"], dict):
                    # decision C: named in the tick's report as waiting for the
                    # train's read-back, whatever the run's own state is
                    out["train"] = dict(out["train"], waiting=waiting)
            # MRG-3: the merged side is read on every tick no train is running
            # in — one listing per base, bounded by the two stored facts
            # while a train runs its landed merge is in no record yet: the read
            # waits for the record, and the bound stays where it is
            running = (out.get("train") or {}).get("state") == "running"
            outside = self._outside(
                now=now, hold=running or bool(getattr(self, "_own_unread", False)))
            if outside:
                out["merged_outside"] = [one.as_dict() for one in outside]
                if isinstance(out.get("train"), dict):
                    out["train"] = dict(
                        out["train"],
                        outside_train=[one.as_dict() for one in outside])
                train_reasons = tuple(train_reasons) + tuple(outside)
            # K1: a condition this hook saw last tick and does not see now was
            # cured; the record ends its episode, and the next one pages again
            seen_now = set()
            for reason in tuple(one.reasons) + tuple(one.revokes) + train_reasons:
                seen_now.add((str(reason.code), str(reason.subject)))
            for number, head, code in self.pending_revokes:
                seen_now.add((str(code), str(number)))
            # decision D: every path that pages reports itself as seen, with the
            # thing its page named -- a path that only paged was never cured, so
            # a returned condition stayed silent
            for code, subject in getattr(self, "_paged", ()) or ():
                seen_now.add((str(code), str(subject)))
            # decision A #5: a started or still-running run is no evidence that
            # the lease is free, and neither is a tick that started nothing. The
            # train's conditions stand until a run's end states what it met.
            for code, subject in self._train_conditions:
                seen_now.add((str(code), str(subject)))
            for code, subject in getattr(self, "_seen", []) or []:
                if (code, subject) not in seen_now:
                    self._clear(code, subject)
            self._seen = sorted([list(pair) for pair in seen_now])
        except Exception as exc:                   # noqa: BLE001 - one refusal
            out["refused"] = {"call": getattr(exc, "call", "bar"),
                              "code": getattr(exc, "code", None)
                              or ifc.ADAPTER_UNKNOWN,
                              "detail": "%s: %s" % (type(exc).__name__,
                                                    str(exc)[:800])}
        finally:
            self.at = None
        # decision A #4: the pages owed from earlier ticks are asked for again,
        # before this tick's own refusals are named
        self._retry_owed()
        self._flush_pages(out, report)
        if self.state_path:
            self._save(getattr(self, "_reader", None))
        self.last = out
        if report is not None:
            holder = getattr(report, "bar", None)
            if isinstance(holder, dict):
                holder.update(out)
            else:
                report.bar = out
        return out

    def _open(self, base):
        listed, why = self._listed(base)
        if listed is None:
            return None, why
        return ([one for one in listed
                 if pr_words.is_open(getattr(one, "state", ""))], "")

    def _listed(self, base):
        """Every PR the host lists for a base, or `(None, why)`."""
        try:
            return list(self.host.list_prs(base) or ()), ""
        except Exception as exc:                   # noqa: BLE001 - named
            return None, getattr(exc, "code", None) or type(exc).__name__

    def _train(self):
        """The shipped train script, started on one tick and read on a later one.

        Nothing is composed here: the script's own CLI does the composition, the
        eject and the recompose. Which members landed is read from the **batch
        records the train writes** (`bar/train.landed`), after every end of a run
        and whatever the printed report says; the report says done, failed and
        the pages. A missing App identity, a `main` branch, an unwired block, a
        run past its limit and a report that cannot be read are **this part's
        named states** — each pages once and leaves the rest of the tick alone. A
        PR merged and missing from the batch record is paged once, through the
        same episode rule.
        """
        import refusal
        import stop as stop_module
        import train as train_module
        body = self.train if isinstance(self.train, dict) else {}
        branch = str(body.get("branch") or "")
        folder = os.path.dirname(self.state_path) if self.state_path else None
        # decision A #5: only a run that ended is evidence of what the train met
        self._train_evidence = False
        if not folder or not os.path.isdir(folder):
            reason = refusal.make("train_unwired", "state",
                                  "the train needs the hook's state root for its "
                                  "queue and its report")
            self._page(reason)
            return {"refused": reason.as_dict(), "batches": [], "landed": [],
                    "pages": [reason.as_dict()]}, (reason,)
        state, report, why, code = train_module.read_script(
            folder, alive=stop_module.alive, kill=self._stop_train,
            exit_code=self._train_exit())
        if state == "running":
            return {"state": "running", "branch": branch, "batches": [],
                    "landed": []}, ()
        if state == "marker_unreadable":
            # decision B: a marker this governor cannot read is kept -- a second
            # train must not start beside the run it names -- and it is paged.
            reason = refusal.make("adapter_unknown", branch, why)
            self._page(reason)
            return {"state": "held", "refused": reason.as_dict(), "batches": [],
                    "landed": [], "pages": [reason.as_dict()]}, (reason,)
        # MRG-3 (decision C): what a record of this base says about the train's
        # own merges is read on **every** tick, not only when a run ends: a
        # record the train left at `merged` names the members whose merge stands
        # without its read-back, and those are never an outside merge.
        numbers, waiting, unread = train_module.own(body, branch)
        self._waiting = set(waiting or ())
        self._own_unread = bool(unread)
        if unread:
            reason = refusal.make("adapter_unknown", branch, unread)
            self._page(reason)
            if state in ("done", "failed", "unreadable") or (
                    state == "timeout" and train_module.over(folder)):
                return {"state": "held", "refused": reason.as_dict(),
                        "batches": [], "landed": [],
                        "pages": [reason.as_dict()]}, (reason,)
        else:
            self._landed |= set(numbers or ())
        if state in ("done", "failed", "unreadable") or (
                state == "timeout" and train_module.over(folder)):
            # LED-4: a member is landed when the train's own durable record of
            # its batch says so -- never when the printed report names it. The
            # records are read after every end of a run, clean or not, and what
            # they say is kept once (a set) and saved before the run's marker
            # goes: a second kill in between used to take the batch back.
            # decision A #5: this end is the evidence -- what it states replaces
            # the conditions the last one stated, and an end that got past them
            # states none, which is what cures them.
            self._train_evidence = True
            self._train_verdict = state in ("done", "failed")
            failure = None
            if state in ("timeout", "unreadable", "failed"):
                name = {"timeout": "train_timeout", "failed": "train_failed"}.get(
                    state, "adapter_unknown")
                failure = refusal.make(name, branch, why)
                self._page(failure, thing=train_module.failure_thing(
                    branch, report, folder))
            # decision A #4: the page stands or is owed, and the save comes after
            # it -- the owed page travels with the landed numbers into one save,
            # and only then does the marker go. A kill before that save repeats
            # this step with the same page's key; a kill after it repeats nothing.
            self._save()
            train_module.forget(folder)
            if failure is not None:
                answer = {"refused": failure.as_dict(), "batches": [],
                          "landed": [], "pages": [failure.as_dict()],
                          "exit": code}
                if isinstance(report, dict):
                    answer["report"] = report
                return answer, (failure,)
        if state in ("timeout", "unreadable", "failed"):
            name = {"timeout": "train_timeout", "failed": "train_failed"}.get(
                state, "adapter_unknown")
            reason = refusal.make(name, branch, why)
            self._page(reason, thing=train_module.failure_thing(
                branch, report, folder))
            answer = {"refused": reason.as_dict(), "batches": [], "landed": [],
                      "pages": [reason.as_dict()], "exit": code}
            if isinstance(report, dict):
                answer["report"] = report
            return answer, (reason,)
        if state == "done" and isinstance(report, dict):
            return report, ()
        stop = train_module.guard_regeneration(
            None, bool(body.get("derived")))
        if stop is not None:
            self._page(stop)
            return {"refused": stop.as_dict(), "batches": [], "landed": [],
                    "pages": [stop.as_dict()]}, (stop,)
        problem = train_module.config_problem(body)
        if problem is not None:
            self._page(problem)
            return {"refused": problem.as_dict(), "batches": [], "landed": [],
                    "pages": [problem.as_dict()]}, (problem,)
        listed, listing_why = self._listed(branch)
        if listed is None:
            reason = refusal.make("adapter_unknown", branch,
                                  "the PRs of the train branch were not read (%s)"
                                  % listing_why)
            self._page(reason)
            return {"refused": reason.as_dict(), "batches": [], "landed": [],
                    "pages": [reason.as_dict()]}, (reason,)
        entries = []
        for pr in listed:
            number = int(getattr(pr, "number", 0) or 0)
            if not number:
                continue
            try:
                view = self.host.pr_state(number)
            except Exception:                      # noqa: BLE001 - by name
                entries.append({"number": number, "ref": "",
                                "invalid": "the PR could not be read"})
                continue
            entry = {"number": int(getattr(view, "number", number)),
                     "ref": str(getattr(view, "head_ref", "") or ""),
                     "head_sha": str(getattr(view, "head_sha", "") or "")}
            run_id = self._entry_run(view)
            if run_id:
                entry["entry_run"] = run_id
            entries.append(entry)
        queue = train_module.queue_of(entries)
        document = train_module.queue_document(queue)
        empty = not document.get("prs")
        if empty and not (self._waiting and body.get("land")):
            # decision A #1: a batch that is not settled gets settled. With an
            # empty queue and a record not settled, the tick starts the shipped
            # command's reconcile-only form below, under the same lease and with
            # nothing composed; a dry train cannot read a base back, so there the
            # record is named as what is missing instead.
            answer = {"state": "idle", "branch": branch, "batches": [],
                      "landed": []}
            if self._waiting:
                answer["not_started"] = (
                    "the train block is a dry run (land is false): it reads no "
                    "base back, so the record waits for the next run that has "
                    "work")
            return answer, ()
        queue_path = os.path.join(folder, "train-queue.json")
        _write_json(queue_path, document)
        started = train_module.start_script(
            body, queue_path, folder,
            timeout_s=float(body.get("timeout_s") or 300),
            starter=stop_module.start, reconcile_only=empty)
        self._train_proc = started
        answer = {"state": "started", "branch": branch, "pid": started.pid,
                  "batches": [], "landed": []}
        if empty:
            answer["reconcile_only"] = True
        return answer, ()

    def _entry_run(self, view):
        """The run that was green on this PR's own head (MRG-3 rule 1), or ""."""
        head = str(getattr(view, "head_sha", "") or "")
        repo = str(getattr(view, "repo", "") or "")
        reader = getattr(self.host, "runs_for_commit", None)
        if not head or reader is None:
            return ""
        try:
            runs = tuple(reader(repo, head) or ())
        except Exception:                      # noqa: BLE001 - unreadable is none
            return ""
        for one in runs:
            if str(getattr(one, "sha", "")) != head:
                continue
            if str(getattr(one, "status", "")).lower() not in (
                    "success", "passed", "green"):
                continue
            return str(getattr(one, "run_id", "") or "")
        return ""

    def _stop_train(self, identity):
        """Kill this script **and its children** when this process started it.

        `gov/stop.kill_tree` is the job-object kill: the run command's children
        go with it. A pid whose creation time is not the one we started is
        another process, and is neither called ours nor killed.
        """
        import stop as stop_module
        proc = getattr(self, "_train_proc", None)
        if proc is None or int(getattr(proc, "pid", 0)) != int(identity.pid):
            return None
        return stop_module.kill_tree(proc)

    def _train_exit(self):
        """The exit code of the run this process started, once it has one."""
        proc = getattr(self, "_train_proc", None)
        if proc is None:
            return None
        try:
            return proc.poll()
        except Exception:                          # noqa: BLE001 - unknown
            return None

    def _outside(self, now=None, hold=False):
        """Merged outside the train: one bounded read of the merged side (MRG-3).

        `list_prs` answers the open side, so a merge is never in that feed: the
        merged side is `host.merged_into(base, since=bound)`, read **once per
        tick per base**, except while a train runs (its own merge is in no record
        yet) and while this base's records cannot be read (nothing is known about
        what the train did) — a merge made between trains is the case the rule
        is for. Two facts keep the read bounded, both in the state file:

        * `merged_from` — the instant this hook began watching the base, written
          on the first read and never re-taken. The first read therefore pages
          nothing older than that starting point, and a restart reads the stored
          fact instead of taking its own clock (which would skip everything
          between the real start and the restart);
        * `merged_through` — the newest merge the last completed read compared,
          moved only after every row was compared and its pages queued. A kill
          between page and save costs a second read, never a lost merge.

        Cost per tick: one listing per base, and one `pr_state` per row merged
        since the bound. A landed merge is compared with everything the train's
        own record ever said it landed, and a record left at `merged` names its
        members as waiting (`bar/train.own`) — decision C: they are the train's
        own, never an outside merge.
        """
        import hosts as hosts_module
        import train as train_module
        bases = []
        branch = str((self.train or {}).get("branch") or "")
        if isinstance(self.train, dict) and branch:
            bases.append(branch)
        reasons = []
        ours = set(self._landed) | set(getattr(self, "_waiting", ()) or ())
        landed = {"landed": [sorted(ours)] if ours else []}
        for base in bases:
            start = self._merged_from.get(base)
            if not start:
                start = hosts_module.iso_at(
                    now if now is not None else time.time())
                # the starting point: this read's own instant, kept, and the
                # answer says so rather than passing off a page as history
                self._merged_from[base] = start
            if hold:
                continue
            through = self._merged_through.get(base) or start
            # the later of the two facts, compared as instants: a restart's
            # clock never moves the bound backwards
            start_at = hosts_module.stamp(start)
            through_at = hosts_module.stamp(through)
            bound = (through if (start_at is not None and through_at is not None
                                 and through_at >= start_at) else start)
            try:
                rows = tuple(self.host.merged_into(base, since=bound) or ())
            except Exception as exc:               # noqa: BLE001 - one named read
                self._note_read_refused(base, exc)
                continue
            reasons.extend(train_module.outside_train(
                landed, rows, page=self._page))
            # every row compared and its pages queued: only now does the
            # watermark move, and it is compared as a time, not as text.
            # Decision A #1: it never passes a row withheld as waiting -- a row
            # held back for the train's own unsettled record is read again until
            # that record says it did not land, and then it is told to the owner
            withheld = set(int(one) for one in
                           getattr(self, "_waiting", ()) or ())
            free, held = [], []
            for one in rows:
                when = hosts_module.stamp(getattr(one, "merged_at", ""))
                if when is None:
                    continue
                number = int(getattr(one, "number", 0) or 0)
                (held if number in withheld else free).append(when)
            if held:
                free = [one for one in free if one < min(held)]
            if free:
                newest = max(free)
                self._merged_through[base] = newest.isoformat()
        return tuple(reasons)

    def _note_read_refused(self, base, exc):
        """A merged listing that failed is named, never read as "nothing merged"."""
        import refusal
        self._page(refusal.make(
            "adapter_unknown", base,
            "the merged side of %r was not read (%s)" % (base,
                                                        type(exc).__name__)))

    def _open(self, base):
        listed, why = self._listed(base)
        if listed is None:
            return None, why
        return ([one for one in listed
                 if pr_words.is_open(getattr(one, "state", ""))], "")

    def _expire_grants(self):
        """The register's own expiry writer, called once; a fault is named.

        `core/grant_register.AuthorityRegister.expire_grants` is the one place a
        grant stops being live; the bar does not keep a second clock and does not
        write a grant row itself. The count is the register's answer, so the tick
        can say what ended.
        """
        if self.conn is None:
            return {"state": "not_read", "ended": [],
                    "code": ifc.ADAPTER_UNKNOWN}
        try:
            import grant_register
            import ledger as ledger_module
            authority = self.ledger
            if authority is None or not hasattr(authority, "connection"):
                authority = ledger_module.Ledger(conn=self.conn)
            ended = grant_register.AuthorityRegister(authority).expire_grants()
        except Exception as exc:                   # noqa: BLE001 - named
            return {"state": "refused", "ended": [],
                    "code": getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                    "detail": str(exc)[:300]}
        return {"state": "read", "ended": [str(one) for one in ended or ()]}

    def _register(self):
        """The grant register over this hook's own ledger (one store)."""
        import grant_register
        import ledger as ledger_module
        authority = self.ledger
        if authority is None or not hasattr(authority, "connection"):
            authority = ledger_module.Ledger(conn=self.conn)
        return grant_register.AuthorityRegister(authority)

    def _carrying(self, number, head, base, act_key):
        """The grant that carries this act now (AUT-1#2), or None.

        The hook asks the one question itself before it records a reliance: the
        register, the repository the governor named, the request, the full head,
        the request's own base, the act's key and this tick's moment.
        """
        import bar_evaluator as evaluator
        try:
            return evaluator.carrying_grant(
                self._register(), repository=self.repository, number=number,
                head=head, base=base, act_key=act_key, at=self.at,
                bases=self._declared())
        except Exception:                          # noqa: BLE001 - nothing proved
            return None

    def _reliance_grants(self, texts):
        """The live typed grants for this head's ticket: `read` or `unread`.

        MRG-4's rule is about an approval that **relied** on a grant. The
        register's grants carry their scope, their source and their expiry (the
        `action_id` a caller hands in is not a column), so the grant an approval
        of a ticket's PR can rely on is a live grant the owner typed for **that
        ticket** (`<key>` or `ticket:<key>`); a grant for another scope — a Done
        grant names the record — is not one. A ticket the head's texts do not
        name has no grant. A register that cannot be read is `unread` with its own
        code: it is never "no grant" and never `grant_expired`.
        """
        ticket = self._ticket(texts)
        if ticket is None:
            return {"state": "read", "grants": []}
        try:
            register = self._register()
            out = []
            for scope in (ticket, "ticket:" + ticket):
                for one in register.grants(scope) or ():
                    if one.grant_id not in out:
                        out.append(str(one.grant_id))
            return {"state": "read", "grants": out}
        except Exception as exc:                   # noqa: BLE001 - unread, not empty
            return {"state": "unread",
                    "code": getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                    "detail": str(exc)[:300], "grants": []}

    #: The states a withdraw is "done" in: the host showed it gone, or the
    #: failure is queued (`pending_revokes`) and paged for the next call; and a
    #: withdrawal that met a later approval of ours (`superseded`, S3-N7) is a
    #: finished act -- there is nothing left for a later tick to try.
    WITHHELD = ("revoked", "already", "revoke_failed", "superseded")

    @staticmethod
    def _grant_ended(one, register):
        """Is this grant past the register's own state or its own expiry?"""
        if str(getattr(one, "state", "") or "") in ("expired", "revoked"):
            return True
        if getattr(one, "consumed_at", None):
            return True
        expires = getattr(one, "expires_at", None)
        if not isinstance(expires, str) or not expires.strip():
            return False
        try:
            return expires <= str(register.now())
        except Exception:                          # noqa: BLE001 - no clock, no claim
            return False

    def _ended_grants(self, row, register):
        """(ended ids, unread code): the register's state for this row's grants.

        **The register's state decides, every tick** — not the ids this tick's
        `expire_grants` call happened to end. A kill between that call's commit
        and this one therefore loses nothing: the next tick reads the same ended
        grants and withdraws the approval. A grant whose row is gone is not live
        either, so it counts as ended; any other unreadable row is the unread
        code, and no claim is made about it.
        """
        ended, unread = [], None
        for grant_id in row.get("grants") or ():
            try:
                one = register.grant(grant_id)
            except Exception as exc:               # noqa: BLE001 - named below
                code = getattr(exc, "code", None) or type(exc).__name__
                if code == ifc.GRANT_MISSING:
                    ended.append(str(grant_id))
                else:
                    unread = code
                continue
            if self._grant_ended(one, register):
                ended.append(str(grant_id))
        return ended, unread

    def _expired_reliance(self, out):
        """MRG-4: revoke every approval of ours that stands under an ended grant.

        Every tick, from the register's state (`_ended_grants`), not from the ids
        this tick ended: that is what makes a kill between the expiry and this
        call lose nothing. A row is marked ended only when the withdraw was read
        back or queued (`WITHHELD`); a register that cannot be read is its own
        code in `reliance_unread` and withdraws nothing. The row is kept so the
        next tick does not re-approve that head until a new grant is live.
        """
        rows = [(number, head, row)
                for (number, head), row in sorted(self.reliance.items())
                if not row.get("ended")]
        if not rows:
            return []
        try:
            register = self._register()
        except Exception as exc:                   # noqa: BLE001 - named, no claim
            out["reliance_unread"] = [{"state": "unread",
                                       "code": getattr(exc, "code", None)
                                       or ifc.ADAPTER_UNKNOWN,
                                       "detail": str(exc)[:300]}]
            return []
        revoked, unread = [], []
        for number, head, row in rows:
            ended, code = self._ended_grants(row, register)
            if code:
                unread.append({"number": int(number), "head": str(head),
                               "code": code})
            if not ended:
                continue
            record = {"number": int(number), "code": "grant_expired",
                      "stale_revoked": [], "grants": ended}
            answer = self._revoke(number, "grant_expired", record, head)
            if str(getattr(answer, "state", "")) in self.WITHHELD:
                row["ended"] = True          # read back, or queued and paged
            revoked.append(record)
        out["revokes"].extend(revoked)
        out["reliance_unread"] = unread
        return revoked

    def _ticket(self, texts):
        """The ticket the head's own texts name, from the project's own list.

        No guessing: the project config states the tickets it selected
        (`selection.keys`), and a head that names none of them is not judged —
        there is no ticket whose ruling could apply.
        """
        joined = "\n".join(str(text or "") for _source, text in texts or ())
        for ticket in self.tickets or ():
            if not ticket:
                continue
            if re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(str(ticket)),
                         joined):
                return str(ticket)
        return None

    def _scope(self, bar, pr=None):
        """J-c's `closure_scope.dispatch_verdict`, over the PR's own change set.

        The bar holds the diff, the head's texts and the register, so the ticket's
        rules are asked here: an owner directive not written back, a path outside
        the owner's ruled scope, a held or untracked GO. **No ruling is a
        refusal** (J-4): a ticket the register holds no owner scope ruling for
        has no ruled paths, and the bar refuses by that name instead of judging
        no scope. An empty change set is not passed as an empty list: the diff
        was already refused (`diff_unread`) if it could not be read.

        W-2: the ticket is the head's own when its texts name one; else the
        ticket of the lane whose branch is the head's (`step/<lane>`, the
        governor's targets); else a named refusal -- a PR with no ticket is never
        approved with no scope.
        """
        import closure_scope
        import refusal
        texts = bar.get("texts")
        changed = bar.get("diff_paths")
        if texts is None or changed is None:
            return None, None
        # AK-4: the ticket of a branch is the lane's own. The head's texts are
        # read only for a head no lane of the project names: a lane cannot reach
        # another ticket's wider scope by writing that ticket's key.
        ticket = None
        if pr is not None:
            ticket = self.lanes.get(str(getattr(pr, "head_ref", "") or ""))
        if ticket is None:
            ticket = self._ticket(texts)
        if ticket is None:
            if not self.tickets and not self.lanes:
                # this bar was given no ticket and no lane at all: there is no
                # set to judge the head against, so nothing is refused (the
                # finding's refusal is for a bar that knows the project's work)
                return None, None
            return refusal.make(
                "scope_ticket_missing", str(getattr(pr, "number", "") or ""),
                "the head's texts name none of the project's tickets and its "
                "branch %r names no lane of the project: no scope can be ruled, "
                "so nothing is approved"
                % (str(getattr(pr, "head_ref", "") or ""),)), None
        joined = "\n".join(str(text or "") for _source, text in texts)
        try:
            answer = closure_scope.dispatch_verdict(
                self._register(), ticket, scope_ruling=None,
                changed=list(changed), ticket_text=joined)
        except closure_scope.ScopeRefused as exc:
            code = str(getattr(exc, "code", "") or "")
            return refusal.make(_SCOPE_CODES.get(code, "scope_refused"),
                                ticket,
                                str(getattr(exc, "detail", "") or code)[:300]), None
        except Exception as exc:                   # noqa: BLE001 - not read
            return refusal.make("scope_refused", ticket,
                                "%s: the register or the scope module did not "
                                "answer" % type(exc).__name__), None
        return None, answer

    def _merged(self, opened):
        """MRG-1: a PR merged at a head other than the evaluated one pages once.

        Every head this hook evaluated is remembered (and restored from the one
        state file). A PR that no longer lists as open is read at the host: a
        merged one whose head is not the evaluated head is a merge the bar never
        judged, and it is paged. A merge at the evaluated head, a close without
        a merge, and an unreadable answer are each their own quiet: the first
        two drop the memory, the third keeps it for the next tick.
        """
        import refusal
        out = []
        for number in sorted(set(self.evaluated) - set(opened)):
            head = str(self.evaluated.get(number) or "")
            try:
                view = self.host.pr_state(int(number))
            except Exception as exc:               # noqa: BLE001 - not read
                out.append({"number": int(number), "state": "unread",
                            "code": getattr(exc, "code", None)
                            or ifc.ADAPTER_UNKNOWN})
                continue
            state = str(getattr(view, "state", "") or "").lower()
            merged_head = str(getattr(view, "head_sha", "") or "")
            self.evaluated.pop(number, None)
            if not (pr_words.is_merged(view.state)
                    or pr_words.closed_without_merge(view.state)) or not head:
                out.append({"number": int(number), "state": state or "unknown",
                            "code": None})
                continue
            if pr_words.is_merged(view.state) and merged_head and                     merged_head != head:
                reason = refusal.make(
                    "merged_head_differs", str(number),
                    "merged at %s; the evaluated head was %s"
                    % (merged_head[:12], head[:12]))
                # decision D: the thing is the pull request and the head it was
                # merged at -- never the sentence that describes the difference
                self._page(reason, thing="%s@%s" % (number, merged_head[:12]))
                out.append({"number": int(number), "state": state,
                            "code": reason.code, "head": merged_head})
                continue
            out.append({"number": int(number), "state": state, "code": None})
        return out

    def _one(self, pr, out):
        import admission
        import approval
        import bar_evaluator as evaluator
        import decision
        import refs as refs_module
        number = int(getattr(pr, "number", 0))
        try:
            # a base this module cannot name is refused by name, never judged
            # as a step PR (MRG-5, r34/r36): one known prefix, then a declared
            # name (main, a sprint branch), letter for letter; every argument is
            # by keyword, so the call's own name can never land in `remotes`
            refs_module.declared(getattr(pr, "base_ref", ""),
                                 names=self._declared(), call="bar_hook")
        except Exception as exc:                   # noqa: BLE001 - named
            code = getattr(exc, "code", None) or "ref_unknown"
            return {"number": number, "approved": False,
                    "codes": [code], "unread": [],
                    "necessity": "unknown", "override": [],
                    "attempt": None, "stale_revoked": []}
        # F-1: the gated host carries no `.repo`; the repository is the one the
        # governor named the target with (`build`'s own input). These four are
        # read for both bases, so the approval block below always has them.
        repo = str(self.repository or getattr(self.host, "repo", "") or "")
        head_now = str(getattr(pr, "head_sha", "") or "")
        base_now = str(getattr(pr, "base_ref", "") or "")
        merge_key = ""
        stores = decision.Stores(
            diff=getattr(self.host, "changed_paths", None),
            tested_tree=lambda _pr: self.trees(_pr),
            receipts=self.receipts, rulings=self.rulings,
            accounts=self.accounts, texts=self._texts, check_authors=self.check_authors,
            expected_contains=bool(self._expect_tree(pr)))
        cfg = {"contains": None, "checkout": self.checkout}
        if self.path_classes is not None:
            # COU-1: the project's own tier rows, read from the project config
            cfg["path_classes"] = dict(self.path_classes)
        read_for, verdict, admission_row, bar = None, None, None, {}
        if self._expect_tree(pr):
            # MRG-5: a PR into `main` is the sprint's admission; only the A/B
            # verdict of S10-C's entry point gives it a check, and the bar's
            # checks run on it exactly as on a step PR's.
            read, bar, unread, _stock = decision.read_all(self.host, number,
                                                          stores, cfg=cfg)
            judged = (self.verdict(pr) if callable(self.verdict)
                      else admission.judged(*(self.verdict or ("", "", ""))))
            decided = admission.check(read, judged, dict(
                bar, registered_branch=self.registered_branch))
            approved, codes = decided.approved, decided.codes
            read_for, verdict = read, decided.bar
            admission_row = decided.as_dict()
            del admission_row["bar"]
        else:
            read, bar, unread, _stock = decision.read_all(self.host, number,
                                                          stores, cfg=cfg)
            # AUT-1#2: the register is read for an exception; `evaluate` only
            # reads it, and the approval write spends it once. The grant this
            # head's approval already relied on is handed in too, so a spent
            # grant of THIS act keeps the approval standing on the next tick.
            try:
                merge_key = (approval.act_key(self.writer, number, head_now)
                             if head_now else "")
            except Exception:                  # noqa: BLE001 - no key, no exception
                merge_key = ""
            bar = dict(bar, repository=repo, base_ref=base_now,
                       bases=self._declared(), at=self.at,
                       grant_register=self._register(), merge_key=merge_key,
                       relied=([self.merge_grants[(number, head_now)]]
                               if (number, head_now) in self.merge_grants else []))
            verdict = evaluator.evaluate(read, bar)
            approved, codes = verdict.approved, verdict.codes
            read_for = read
        scope_reason, scope_answer = self._scope(bar, pr)
        if scope_reason is not None:
            # J-c's call: the PR's own diff against the owner's ruled scope of
            # its ticket. A refusal here is the bar's, before any write — and
            # `scope_outside` is judged with the bar's own refusals by the
            # exception, so a grant fitted for this merge can except it, while
            # any other scope code still refuses.
            codes = list(codes) + [scope_reason.code]
            approved = False
            if scope_reason.code in evaluator.GRANT_EXCEPTABLE:
                excepted = evaluator.grant_exception(
                    read_for, bar, list(getattr(verdict, "reasons", ())
                                        or ()) + [scope_reason])
                if excepted is not None:
                    verdict = verdict._replace(approved=True, grant=excepted)
                    approved, codes = True, []
        head = str(getattr(pr, "head_sha", "") or "")
        if head:
            # MRG-1: the SHA this verdict is for; the merge is read against it
            self.evaluated[number] = head
        entry = {"number": number, "approved": approved,
                 "codes": list(codes), "unread": list(unread),
                 "necessity": getattr(verdict, "necessity", "unknown"),
                 "override": list(getattr(verdict, "override", ()) or ()),
                 "attempt": None, "stale_revoked": []}
        if admission_row is not None:
            entry["admission"] = admission_row
        if scope_answer is not None:
            entry["scope"] = scope_answer
        elif scope_reason is not None:
            entry["scope"] = scope_reason.as_dict()
        # COU-4: the ticket's open council findings go on the request as
        # information, before the approval and beside it. Nothing here reaches
        # `approved`: a finding never withholds, grants or withdraws one.
        entry["findings"] = self._findings(pr, bar.get("texts"))
        held = self.reliance.get((number, head)) if head else None
        relied = self._reliance_grants(bar.get("texts")) if head else {
            "state": "read", "grants": []}
        if relied["state"] == "unread":
            # MRG-4 R24: a register that cannot be read is its **own** code. No
            # approval is written and nothing is withdrawn — the standing
            # approval is not touched on a read that failed, and the head is not
            # told it stood under an ended grant
            codes = list(codes) + [relied["code"]]
            entry["approved"] = False
            entry["codes"] = list(codes)
            entry["register"] = {key: relied[key]
                                 for key in ("state", "code", "detail")}
            return entry
        live = list(relied["grants"])
        if approved and held and held.get("ended") and not live:
            # MRG-4: this head's approval came under a grant that has ended; the
            # bar gives no approval for this head until a new grant for the
            # merge of the ticket is live, so the withdrawal stands
            codes = list(codes) + ["grant_expired"]
            approved = False
            entry["approved"] = False
            entry["codes"] = list(codes)
            entry["grant_expired"] = {
                "grants": list(held.get("grants") or ()), "live": live}
        # AD-1/S-3: an approval of ours on a head this pull request no longer is
        # is withdrawn on every tick, whatever this decision says about the
        # present head -- an approved H2 does not leave H1 standing. A present
        # head this decision refuses is withdrawn too. The withdrawal runs
        # before the approval below, so a request-level approval (Bitbucket's)
        # is not read as the present head's own. AM-2: while an older head's
        # withdrawal is not confirmed, this request gets no approval in this
        # tick -- the next tick asks the withdrawal again, first, and approving
        # the present head now would leave the older one unwithdrawable (the
        # ledger would hold a later approval at the head the request carries).
        try:
            stale = self._ours(pr)
        except ifc.InterfaceRefused as exc:
            entry["stale_unread"] = {
                "state": "unread", "code": exc.code,
                "detail": str(getattr(exc, "detail", "") or "")[:300]}
            stale = ()
        present = str(getattr(pr, "head_sha", "") or "")
        unconfirmed = []
        for head_at in stale:
            if approved and head_at == present:
                continue
            answer = self._revoke(
                number,
                "head_moved" if head_at != present else "approval_revoked",
                entry, head_at)
            if head_at != present and answer.state != "revoked":
                unconfirmed.append({"head": head_at, "state": answer.state,
                                    "codes": list(answer.codes or ())})
        if unconfirmed:
            approved = False
            entry["approved"] = False
            entry["approval_held"] = {
                "state": "held", "code": "revoke_failed",
                "heads": unconfirmed}
        if approved:
            grant_now = getattr(verdict, "grant", None)
            if grant_now and self._carrying(number, head, base_now,
                                            merge_key) is not None:
                # AUT-1#2: the hook asks the one question itself; the merge
                # grant this act spends is written BEFORE the spend, so a crash
                # between the spend and the send still names its grant on the
                # next tick — the spend alone leaves nothing.
                self.merge_grants[(number, head)] = str(grant_now["grant_id"])
                self._save()
            attempt = approval.approve_one(
                self._gated(), read_for, verdict, writer=self.writer,
                outcome_path=self._outcome_path(), settle=self.settle,
                account=self.account,
                grant_register=self._register() if grant_now else None,
                repository=repo, bases=self._declared(), at=self.at)
            entry["attempt"] = attempt.as_dict()
            if grant_now:
                entry["grant"] = verdict.grant
            if live:
                self.reliance[(number, head)] = {"grants": list(live),
                                                 "ended": False}
                entry["grants"] = list(live)
            elif held and held.get("grants"):
                entry["grants"] = list(held["grants"])
        return entry

    def _findings(self, pr, texts):
        """COU-4: the ticket's open council findings, listed on the request.

        Information for the owner's merge decision and nothing else: the write is
        `approval.post_findings`', and nothing here reaches `approved` -- a
        finding never withholds, grants or withdraws an approval (owner ruling).
        The list is the ticket's, the one the head's own texts name, and only its
        source `council`: another source's finding is not a council's word.
        `post_findings` keys a list by its head and its content, so a second tick
        posts nothing new, a changed list is another object, and a closed finding
        leaves the list. A store that cannot be read, and a post that failed, are
        named here and asked again on the next tick; a read that failed is never
        posted as "no findings" (CLO-3, D4).
        """
        import approval
        ticket = self._ticket(texts)
        if ticket is None:
            return {"state": "no_ticket"}
        try:
            import closure_store
            store = closure_store.ClosureStore(self.ledger)
            reading = store.findings(self.conn, ticket)
        except Exception as exc:                   # noqa: BLE001 - a read, named
            return {"state": "unread", "code": "findings_unreadable",
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:200])}
        if not reading.ok:
            return {"state": "unread",
                    "code": reading.code or "findings_unreadable",
                    "detail": str(reading.detail or "")[:200]}
        lines = ["%s: %s" % (one.finding_id, one.summary)
                 for one in reading.rows
                 if one.open and one.source == "council"]
        try:
            attempt = approval.post_findings(self._gated(), pr, lines,
                                             writer=self.writer,
                                             settle=self.settle)
        except Exception as exc:                   # noqa: BLE001 - the act's own
            return {"state": "unknown", "code": "findings_post_failed",
                    "listed": len(lines),
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:200])}
        # `approved` is the act's own word for a list that landed; the rest is
        # `already` (one list stands), `refused` or `unknown`, said as it is
        out = {"state": "posted" if attempt.state == "approved" else attempt.state,
               "key": attempt.key, "head": attempt.head, "listed": len(lines),
               "wrote": bool(attempt.wrote)}
        if attempt.reasons:
            out["code"] = attempt.codes[0]
            out["detail"] = attempt.reasons[0].detail
        return out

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

    def _declared(self):
        """The base names this hook's project declares (r34, r36).

        `main`, the registered sprint branch, and the bar config's bases that are
        sprint branches (`integration/...`). `build` refuses any other base when
        it reads the config, so nothing else arrives here.
        """
        names = ["main"]
        if self.registered_branch:
            names.append(self.registered_branch)
        for one in self.bases:
            text = str(one)
            if text == "main" or text.startswith("integration/"):
                names.append(text)
        return tuple(dict.fromkeys(names))

    def _expect_tree(self, pr):
        """Into `main` the tree test; into a sprint branch the compare.

        The base is read through `refs.declared`, the one place a spelling of a
        declared base is resolved (MRG-5, r34): `refs/heads/main` and
        `origin/main` are the admission's base, and the registered sprint branch
        is a step PR's. A base that names neither is not read here --
        `_one` refuses that PR by name before it is judged.
        """
        import refs
        try:
            return refs.declared(getattr(pr, "base_ref", ""),
                                 names=self._declared(), call="bar_hook") == "main"
        except Exception:                          # noqa: BLE001 - _one names it
            return False

    def _gated(self):
        return self.gate.gated_code_host(self.host) if self.gate else self.host

    def _ours(self, pr):
        """Every head this PR carries a standing approval of ours at (S-3).

        What we approved is our own remote-writes rows, never the platform's
        view of the present head: a real GitHub states a check per sha, so at a
        moved head its read answers nothing about the old one, and Bitbucket's
        approval is of the request. `approval.what_stands` is the one rule: the
        approvals and withdrawals of ours at each head in the order the record
        holds them, and the last confirmed one decides -- an approval stands, its
        withdrawal does not, and an act whose outcome is not read back yet counts
        as standing. A store that cannot be read is raised, never read as "no
        approval".
        """
        import approval
        import refusal
        listing = getattr(self.writer, "intents", None)
        if not callable(listing):
            # a scene's stand-in writer has no rows of ours; its host's own
            # answer is the only evidence there is (the product's writer always
            # has the store, and the store is what the rule reads)
            if self.writer is None:
                return []
            try:
                pairs = tuple(self.host.approvals_at(
                    int(pr.number), getattr(pr, "head_sha", "")) or ())
            except Exception:                      # noqa: BLE001 - unknown
                return []
            return [head for account, head in pairs
                    if head and getattr(account, "id", "") == self.account]
        try:
            heads = approval.what_stands(self.writer, int(pr.number)) or {}
        except refusal.BarRefused as exc:
            raise ifc.InterfaceRefused(
                "RemoteWriter", "intents",
                getattr(exc, "source_code", None) or ifc.ADAPTER_UNKNOWN,
                "the intent store could not be read (%s): no standing "
                "approval can be told" % (str(getattr(exc, "detail", ""))[:200],)
            ) from None
        return sorted(head for head, one in heads.items() if one.standing)

    def _revoke(self, number, code, entry, head=None):
        import approval
        import refusal
        try:
            answer = approval.revoke(self._gated(), int(number), str(head),
                                     reason=refusal.make(code, str(number), ""),
                                     writer=self.writer, settle=self.settle)
        except Exception as exc:                   # noqa: BLE001 - kept
            answer = approval.Attempt(
                "revoke_failed", "", str(head),
                (refusal.make(code, str(number), ""),
                 refusal.make("revoke_failed", str(number),
                              getattr(exc, "code", None) or "unknown")))
        entry.setdefault("stale_revoked", []).append(answer.as_dict())
        if answer.state == "revoke_failed":
            self._queue_revoke(number, head, code)
            # decision D: the withdrawal is one condition of the pull request, so
            # two heads of it are one identity and a refusal names it once
            self._page(refusal.make("revoke_failed", str(number),
                                    "the host did not show it gone: retried"))
        else:
            # it landed (or was moot: a later approval of ours stands): the
            # queue holds no copy of this withdrawal any more
            self._dequeue_revoke(number, head)
        if head and answer.state in self.WITHHELD:
            # F-7: a withdrawn approval does not come back through the same
            # spent grant — the reliance names the grant of an act that was
            # taken away, and a later revert asks the register afresh.
            if self.merge_grants.pop((int(number), str(head)), None) is not None:
                self._save()
        return answer

    def _queue_revoke(self, number, head, code):
        """One entry per withdrawal: the same (number, head) is queued once.

        S3-N7 (finding 4): a failing tick used to append the same tuple again and
        again -- and a second reason for the same withdrawal made a second entry
        too -- while a landed withdrawal left a stale copy behind. Two reasons for
        one (number, head) are one withdrawal: the queue keeps the first, and the
        tuple carries the code it was queued under. The queue is the withdrawal's
        memory, not a log.
        """
        entry = (int(number), str(head or ""), str(code))
        if not any(int(one[0]) == entry[0] and str(one[1] or "") == entry[1]
                   for one in self.pending_revokes):
            self.pending_revokes.append(entry)
        return entry

    def _dequeue_revoke(self, number, head):
        """Drop every queued copy of this withdrawal (whatever reason it carried)."""
        self.pending_revokes = [
            one for one in self.pending_revokes
            if not (int(one[0]) == int(number)
                    and str(one[1] or "") == str(head or ""))]

    def _page(self, reason, key=None, thing=None):
        """One page for one condition about one thing; its episode makes it new.

        Decision D: a page's identity is the condition, the thing it is about (a
        PR number with its head, a base, or a run) and the episode it stands at --
        never the diagnostic text. Every path that pages reports itself as seen,
        so a cure is noticed and a return is a new page.
        """
        if self.page is None:
            return None
        thing = str(thing if thing is not None else getattr(reason, "subject", ""))
        code = getattr(reason, "code", "") or ""
        # K1: the key carries the episode, so a failure that was cured and comes
        # back is another page (the first episode keeps the old key)
        # one repository's PR 1 is not another's: the key says whose it is
        key = key or _page_key(code, "%s|%s" % (self._scope_key(), thing)
                               if self.train else thing)
        episode = self._episode(code, thing)
        if episode not in (None, 1, "1"):
            key = "%s:%d" % (key, episode)
        self._paged_seen(code, thing)
        try:
            answer = self.page(reason, key)
        except Exception as exc:                   # noqa: BLE001 - named, not lost
            # r1: a page that could not be delivered is not silence. The tick's
            # own report names it, with the code the page path refused, so the
            # condition that asked for it is never hidden behind a swallow.
            # Decision A #4: it is owed too -- written into the state file by the
            # caller's save and tried again on every later tick until it stands.
            self._owed[key] = {"code": code, "subject": str(reason.subject),
                               "detail": str(reason.detail),
                               "thing": thing, "episode": int(episode or 1),
                               "scope": self._scope_key()}
            self.pages_refused = list(getattr(self, "pages_refused", [])) + [{
                "call": "page",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": str(exc)[:300],
                "key": key}]
            return None
        self._owed.pop(key, None)
        return answer

    def _paged_seen(self, code, thing):
        """This tick saw the condition: a cure is what a later return is measured by."""
        rows = getattr(self, "_paged", None)
        if not isinstance(rows, list):
            rows = []
        if (code, thing) not in rows:
            rows.append((code, thing))
        self._paged = rows

    def _retry_owed(self):
        """Try every page the writer refused, once, with the identity it had.

        Decision A #4: a page is owed until it stands. It is kept in the state
        file in the same save as the end of the run it is about -- the run's
        marker may go -- and every later tick asks the writer again with the same
        key and the same words, so one condition is one page however many ticks
        it takes. The condition itself is not marked as seen here: this is a
        delivery, not a reading.
        """
        import refusal
        for key in sorted(self._owed):
            row = self._owed.get(key) or {}
            if row.get("scope") and row["scope"] != self._scope_key():
                continue     # another repository's page: its own owner gets it
            if self.page is None:
                return
            try:
                self.page(refusal.make(str(row.get("code") or "adapter_unknown"),
                                       str(row.get("subject") or ""),
                                       str(row.get("detail") or "")), key)
            except Exception as exc:               # noqa: BLE001 - still owed
                self.pages_refused = list(getattr(self, "pages_refused", [])) + [{
                    "call": "page",
                    "code": getattr(exc, "code", None) or type(exc).__name__,
                    "detail": str(exc)[:300],
                    "key": key}]
                continue
            self._owed.pop(key, None)

    def _flush_pages(self, out, report):
        """Carry the pages this tick could not deliver into its own report."""
        if not getattr(self, "pages_refused", None):
            return
        # decision D: one refused page is named once per tick -- two pending
        # heads of one PR reached one identity and were named twice
        named, seen = [], set()
        for one in self.pages_refused:
            if str(one.get("key") or "") in seen:
                continue
            seen.add(str(one.get("key") or ""))
            named.append(dict(one))
        out["pages_refused"] = named
        if report is not None:
            report.named.extend(dict(one) for one in named)
        self.pages_refused = []                    # one tick names its own only

    def _outcome_path(self):
        if not self.state_path:
            return None
        return os.path.join(os.path.dirname(self.state_path), OUTCOMES_NAME)


def _write_json(path, body):
    """One JSON file, written aside and replaced: no half a queue."""
    folder = os.path.dirname(os.path.abspath(path))
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    aside = path + ".tmp"
    with open(aside, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(body, sort_keys=True))
    os.replace(aside, path)


def build(config, *, host=None, writer=None, page=None, posted=None,
          state_root=None, gate=None, conn=None, ledger=None, repository=None):
    """The hook a governor's config names, with every reader built here."""
    body = (config or {}).get("bar")
    if not body:
        return None
    if not isinstance(body, dict):
        raise HookRefused("build", ifc.REQUEST_INVALID,
                          "the bar block is not an object")
    path_classes = _path_classes_reader(body)()
    # r36 (3): a base this bar judges is `main` or a sprint branch
    # (`integration/...`). Any other base in the config is refused here, by name:
    # a project whose main branch has another name is not judged as a step PR --
    # that is a named limit of this build, and the message says so.
    bases = _judged_bases(body.get("bases") or (), "build")
    # the governor's own store; a second copy of the path in the bar block is
    # not needed for the A/B verdict to be read
    body = dict(body, db=body.get("db") or config.get("db"))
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
    trees = _trees_reader(body, conn)
    checkout = body.get("repo_checkout") or (config or {}).get("repo_checkout")
    receipts = _receipts_reader(body, conn, ledger, host, trees,
                                checkout=checkout)
    rulings = _rulings_reader(body, conn, ledger)
    train = None
    if body.get("train"):
        import train as train_module
        if not isinstance(body["train"], dict):
            raise HookRefused("build", ifc.REQUEST_INVALID,
                              "the train block is not an object")
        train = dict(body["train"])
    state_path = os.path.join(str(state_root), STATE_NAME) if state_root else None
    sprint = str(body.get("sprint") or "").strip()
    registered = str(body.get("registered_branch") or "").strip()
    if not registered and sprint:
        registered = "integration/%s" % sprint
    hook = Hook(host=host, account=account, writer=writer, gate=gate,
                refs=body.get("refs") or (), expected=body.get("expected") or {},
                bases=bases, accounts=accounts,
                receipts=receipts, rulings=rulings, trees=trees, page=page,
                posted=posted, state_path=state_path,
                settle=body.get("settle") or 60, conn=conn, ledger=ledger,
                train=train, verdict=_verdict_reader(body, conn),
                registered_branch=registered,
                path_classes=path_classes, tickets=_tickets_reader(body)(),
                lanes=_lanes_reader(config)(),
                checkout=body.get("repo_checkout") or (config or {}).get(
                    "repo_checkout"),
                repository=(repository if repository is not None
                            else (config or {}).get("repository")))
    hook._load()
    return hook


def _judged_bases(bases, call):
    """The bases this bar judges: `main` and sprint branches (r36).

    A config base is normalised by the one ref reader and must then be `main` or
    start with `integration/`. Anything else is `base_unknown`, named where the
    config is read: a project whose main branch has another name is not judged as
    a step PR -- this build does not know it, and refusing is the safe side.
    """
    import refs
    out = []
    for one in bases:
        if not isinstance(one, str) or not one.strip():
            raise HookRefused(call, ifc.REQUEST_INVALID,
                              "a base in the bar config is not text: %r" % (one,))
        try:
            name = refs.normalise(one, call)
        except Exception as exc:                   # noqa: BLE001 - named
            raise HookRefused(call, getattr(exc, "code", None) or "ref_unknown",
                              "the bar config's base %r cannot be read (%s)"
                              % (one, getattr(exc, "detail", "") or "")) from None
        if name != "main" and not name.startswith("integration/"):
            raise HookRefused(
                call, "base_unknown",
                "the bar config names the base %r; this bar judges `main` and "
                "sprint branches (`integration/...`) only -- a project whose "
                "main branch has another name is not judged as a step PR, which "
                "is a named limit of this build" % (one,))
        if name not in out:
            out.append(name)
    return tuple(out)


def _path_classes_reader(body):
    """The project's tier rows, from the project config the governor read.

    The bar's config names the project's config (a path) or the block itself; a
    path is validated by `core/project_config` (so the project's file is the one
    the governor read), and either way the rows go through `tier.path_classes` —
    the one table — so a project can extend the classes and never shorten or
    lower them.
    """
    def read():
        import tier
        source = body.get("path_classes")
        if not source:
            return None
        if isinstance(source, str):
            import project_config
            loaded = project_config.load(source)
            value = loaded.get("path_classes")
            return _plain(value) if value else None
        if not isinstance(source, dict):
            raise ifc.InterfaceRefused("ProjectConfig", "path_classes",
                                       ifc.SCHEMA_REFUSED,
                                       "the path classes are not an object")
        value = _plain(source)
        try:
            tier.path_classes(value)
        except tier.TierRefused as exc:
            raise ifc.InterfaceRefused("ProjectConfig", "path_classes",
                                       ifc.SCHEMA_REFUSED,
                                       getattr(exc, "code", "tier_refused")) \
                from None
        return value
    return read


def _plain(value):
    """A validated config's frozen value as plain JSON: dicts, lists, strings.

    `project_config.Validated` is frozen in depth (a mapping is a proxy), and
    `tier.path_classes` takes the shape it documents, so the one rule is applied
    to a plain copy and never to a proxy it would refuse for its type.
    """
    if isinstance(value, dict) or hasattr(value, "items"):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _tickets_reader(body):
    """The tickets the project selected, from the project config it read."""
    def read():
        import project_config
        source = body.get("project")
        if not isinstance(source, str) or not source:
            source = body.get("tickets_from")
        if not source:
            return ()
        loaded = project_config.load(source)
        keys = (loaded.get("selection") or {}).get("keys") or ()
        return tuple(str(one) for one in keys if one)
    return read


def _lanes_reader(config):
    """The lane's branch -> its ticket, from the governor's own targets (W-2).

    A target's lane is placed on `step/<lane>` (the one spelling
    `lane_workspace.branch_of` writes), so a head whose own texts name no ticket
    is judged by the ticket of the lane whose branch it is.
    """
    def read():
        import lane_workspace
        out = {}
        for one in (config or {}).get("targets") or ():
            if not isinstance(one, dict):
                continue
            lane = one.get("lane")
            ticket = one.get("tracker_ticket")
            if not isinstance(lane, str) or not lane.strip():
                continue
            if not isinstance(ticket, str) or not ticket.strip():
                continue
            try:
                branch = lane_workspace.branch_of(lane)
            except Exception:                  # noqa: BLE001 - not a lane
                continue
            out[branch] = ticket.strip()
        return out
    return read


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


def _receipts_reader(body, conn, ledger=None, host=None, trees=None,
                     checkout=None):
    """The acceptance receipt for the head's tree, from the receipt store.

    The store's own table is read for one row at this tree whose terminal status
    is a pass, and the row is validated through the store's own `validate`. The
    tree is the one `receipts.tree_of` proves — the host's answer, or git's own
    object for the commit where the host states no tree id — so the reader looks
    up the tree the issuer wrote, no other.
    """
    def read(pr):
        import receipt_store
        import receipts as receipts_module
        import refusal
        if conn is None:
            raise ifc.InterfaceRefused("ReceiptStore", "read",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no control store is open")
        head = str(getattr(pr, "head_sha", "") or "")
        tree, why = None, ""
        if host is not None:
            answer = receipts_module.tree_of(host, head, checkout)
            tree, why = answer.tree or None, answer.why
        if tree is None and trees is not None:
            # the vehicle's tested tree, if it has one: the admission path
            try:
                stated = trees(pr)
            except Exception:                      # noqa: BLE001 - not read
                stated = None
            if isinstance(stated, str) and stated:
                tree = stated
        if tree is None:
            raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no tree for this head was read, from the "
                                       "host, from git or from the tested record"
                                       + (": %s" % why if why else ""))
        try:
            rows = conn.execute(
                "SELECT acceptance_item, id, terminal_status FROM receipts "
                "WHERE tree_hash=? AND acceptance_item=? ORDER BY rowid DESC",
                (tree, receipts_module.ITEM)).fetchall()
        except Exception as exc:                   # noqa: BLE001 - named
            code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
            raise ifc.InterfaceRefused("ReceiptStore", "read", code,
                                       "the receipts are unreadable (%s)"
                                       % (code,))
        newest = {}
        for item, receipt_id, status in rows:
            newest.setdefault(item, (receipt_id, status))
        if not newest:
            return (refusal.make("receipt_missing", tree[:12],
                                 "no receipt of the required runs at the head "
                                 "validates for this tree: an acceptance-test or "
                                 "an item receipt at the same tree is not this "
                                 "head's required checks"),)
        store = receipt_store.ReceiptStore(ledger or conn)
        out = []
        for item, (receipt_id, status) in sorted(newest.items()):
            if status != "passed":
                out.append(refusal.make(
                    "receipt_missing", "%s %s" % (tree[:12], item),
                    "the newest receipt of this item is %r" % (status,)))
                continue
            try:
                one = store.validate(receipt_id, tree)
            except Exception as exc:               # noqa: BLE001 - named
                out.append(refusal.make(
                    "receipt_missing", "%s %s" % (tree[:12], item),
                    getattr(exc, "code", None) or "unreadable"))
                continue
            if one is None:
                out.append(refusal.make(
                    "receipt_missing", "%s %s" % (tree[:12], item),
                    "the receipt does not validate for this tree"))
        return tuple(out)
    return read


def _rulings_reader(body, conn, ledger=None):
    """The owner's own rulings, read from the register through the ledger.

    The register's rows are what counts: an owner's ruling, verbatim, whose text
    still hashes to the hash it stored. The bar then reads each ruling's text
    against the paths of the diff. An unreadable register is a refusal, never an
    empty list.
    """
    def read():
        import ledger as ledger_module
        if conn is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "read",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no control store is open")
        try:
            rows = conn.execute(
                "SELECT id, kind, text, text_hash, author_kind, verbatim "
                "FROM rulings ORDER BY created_at, rowid").fetchall()
        except Exception as exc:                   # noqa: BLE001 - named
            raise ifc.InterfaceRefused("AuthorityRegister", "read",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the register's rulings are unreadable "
                                       "(%s)" % type(exc).__name__)
        digest = ledger_module.text_hash
        out = []
        for row in rows:
            out.append({"id": row[0], "kind": row[1], "text": row[2],
                        "text_hash": row[3], "author_kind": row[4],
                        "verbatim": bool(row[5]),
                        "verbatim_hash": digest(row[2]) == row[3]})
        return tuple(out)
    return read


def _trees_reader(body, conn):
    """The tested tree, from the newest verdict the package's own rule passes.

    `ab_verdict.may_close` is the rule (a newest verdict standing on that tree and
    manifest, every item closed or waived); a FAIL, a NOT_MEASURED or a verdict
    whose waivers are not complete gives no tree at all, so an admission PR
    cannot pass a tree test on a verdict that is not a pass.
    """
    def read(pr):
        import ab_verdict
        sprint = str(body.get("sprint") or "").strip()
        db = body.get("db")
        if conn is None or not sprint or not db:
            return None
        rows = ab_verdict._verdicts(conn, sprint)
        if not rows:
            return None
        newest = rows[0]
        tree = newest.get("b_tree_sha")
        manifest = newest.get("b_manifest_hash")
        if not tree or not manifest:
            return None
        if str(newest.get("verdict")) not in ("PASS", "NO OUTPUT CHANGE"):
            return None
        answer = ab_verdict.may_close(db, sprint, tree, manifest)
        if not answer.allowed:
            return None
        return tree
    return read


def _verdict_reader(body, conn):
    """The sprint's A/B verdict, in the shape the admission's one judge takes.

    `ab_verdict.may_close` is the rule (a newest verdict standing on that tree
    and manifest, every item closed or waived): a verdict that is not a pass, or
    one whose waivers are not complete, names no tested tree, so the admission
    gets `verdict_failed` or `verdict_missing`. The head is not in the store's
    columns, so the head check stays the tree's and the source's.
    """
    def read(pr):
        import ab_verdict
        import admission
        sprint = str(body.get("sprint") or "").strip()
        db = body.get("db")
        if conn is None or not sprint or not db:
            return admission.judged("", "", "")
        try:
            rows = ab_verdict._verdicts(conn, sprint)
        except Exception:                          # noqa: BLE001 - not read
            return admission.judged("", "", "")
        if not rows:
            return admission.judged("", "", "")
        newest = rows[0]
        verdict = str(newest.get("verdict") or "")
        tree = str(newest.get("b_tree_sha") or "")
        manifest = str(newest.get("b_manifest_hash") or "")
        if verdict in admission.PASSING and tree and manifest:
            try:
                allowed = ab_verdict.may_close(db, sprint, tree, manifest).allowed
            except Exception:                      # noqa: BLE001 - not read
                allowed = False
            if not allowed:
                tree = ""
        return admission.judged(verdict, tree, "")
    return read


def install(config, **kwargs):
    """Register the seam; a config without a bar block registers nothing."""
    import gov
    hook = build(config, **kwargs)
    if hook is not None:
        gov.register("bar", hook.tick)
    return hook
