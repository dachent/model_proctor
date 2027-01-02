#!/usr/bin/env python3
"""tick — the governor as it ships: one process, one mutex, one tick (P1).

Start-up, in this order, and every fault is typed (B9):

  1. **the mutex, for the life of the process** (B5): `Global\\bvh-governor-<digest
     of the resolved state root>`. Two governors on one root are impossible; two
     roots do not disturb each other; a mutex that cannot be opened at all counts
     as held;
  2. **the adapters** (B14): one family by the name in the config, from the
     closed table in `adapters.py`; unknown or absent refuses to start, and the
     raw tracker and code host are wrapped here, in `core/outbound_gate.py`. The
     raw tracker is used by exactly one function — the page for a store that
     cannot be read (`pages.page_unreadable`);
  3. **the release** (`release.py`): the installed files compared with their
     manifest, the comparison's duration recorded, its revision against the
     authorized one; a changed file is a condition and a page, a different
     revision refuses the start;
  4. **the store**; a store of another schema version refuses, is paged through
     the unreadable path and leaves a record where one can be written;
  5. the spill drained, the spool taken, **the holds evaluated** — also when the
     tick is paused or stopped (B13) — a **cap reading taken by the tick itself**,
     the cap decision, dispatch (release gate, pause, targets, starts and wakes,
     red main, asks, preflight records), the sweep and the session-end pair;
  6. **the tick record is written always** when the store can be read, then the
     board is published and the heartbeat runs — a heartbeat exists only for a
     tick that completed.

One clock: `clock.now` is the only place in `gov/` that formats a time (B1).

Stdlib only, Python 3.10.
"""
import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapters as adapters_module  # noqa: E402
import cap_meter  # noqa: E402
import clock  # noqa: E402
import closing  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import owner_channel  # noqa: E402
import pages  # noqa: E402
import release as release_module  # noqa: E402
import remote_writes  # noqa: E402
import standing_rules  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

INTERFACE = "Governor"
#: The mutex lives in core now (`state_service.GovernorLock`), so `init_lock`,
#: a restore and the installer take the very same one (LED-1 R24 step 1). The
#: name stays here for the governor's own callers.
GovernorLock = state_service.GovernorLock
TICK_SECONDS = 30
#: STO-4: the lane an incident is opened on when the closing session has none.
#: It answers to no lane, so it blocks none by lane -- and the incident page
#: lists every open incident, so a hit in a lane-less session is still visible.
NO_LANE = "(session with no lane)"
EXIT_OK = 0
EXIT_REFUSED = 2
KEEP_TRASH_DAYS = 14
CONFIG_REQUIRED = ("db", "spool", "state", "custody", "gov", "manifest",
                   "authorized", "adapters")
#: The fake family's own keys: the test family's stand-ins (`fake_host`,
#: `fake_tracker`, `fake_code_host`). Read only when `adapters` is `fake`, and
#: refused for every other family before anything is built.
FAKE_KEYS = ("fake_host", "fake_tracker", "fake_code_host")
CONFIG_OPTIONAL = ("sessions", "policy", "page_ticket", "targets", "cap",
                   "bar", "instance_id", "host_pages", "installed", "roster",
                   "seats", "lock", "lock_root",
                   "fake_host", "fake_tracker", "fake_code_host",
                   "heartbeat_ticket", "retry",
                   "host_ttl_seconds", "backups", "backup_interval_seconds",
                   "wal_ceiling_bytes", "wal_read_bound_seconds", "project",
                   "project_sha256", "anchor_issue", "anchor_author",
                   "planner", "repo_checkout",
                   # AJ-1: the first tick on a copy is a rehearsal; the switch
                   # is asked at the remote writer and the session host adapter
                   "rehearsal")
MARKER_KEYS = ("sid", "log", "trace")#: A marker that cannot be read is paged after this many ticks (Z1).
MARKER_PAGE_AFTER = 5


class GovRefused(RuntimeError):
    """A start or a tick this governor will not run."""

    def __init__(self, call, code, detail=None, report=None):
        self.call = call
        self.code = code
        self.detail = detail
        self.report = report
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


@dataclass
class TickReport:
    at: str
    tick: int = 0
    adapters: dict = field(default_factory=dict)
    release: dict = field(default_factory=dict)
    schema: dict = field(default_factory=dict)
    env: dict = field(default_factory=dict)
    spool: dict = field(default_factory=dict)
    hold: dict = field(default_factory=dict)
    cap: dict = field(default_factory=dict)
    backup: dict = field(default_factory=dict)
    wal: dict = field(default_factory=dict)
    anchor: dict = field(default_factory=dict)
    figures: dict = field(default_factory=dict)
    stops: dict = field(default_factory=dict)
    dispatch: dict = field(default_factory=dict)
    sweep: dict = field(default_factory=dict)
    #: SES-1: the handover list's import this tick (absent, imported, or named).
    bootstrap: dict = field(default_factory=dict)
    sessions: list = field(default_factory=list)
    asks: dict = field(default_factory=dict)
    closing: dict = field(default_factory=dict)
    pages: list = field(default_factory=list)
    incidents: dict = field(default_factory=dict)
    turns: dict = field(default_factory=dict)
    standing: dict = field(default_factory=dict)
    closure_drift: dict = field(default_factory=dict)
    planner: dict = field(default_factory=dict)
    alarm: dict = field(default_factory=dict)
    conditions: list = field(default_factory=list)
    #: Every page's condition opened this tick: `clear_conditions` must keep it,
    #: or the next tick re-opens it at the next occurrence and a live condition
    #: pages again (K1). Filled by `dispatch.page_condition`.
    conditions_seen: list = field(default_factory=list)
    #: Conditions whose reading **failed** this tick: they stay open, because the
    #: tick did not read the opposite (READ7-B: a blind read is not a cure).
    conditions_blind: list = field(default_factory=list)
    #: The owner channel's own answer for this tick (items, acts, refused,
    #: relayed, waiting, unclear): the stage's return, kept in the record.
    owner: dict = field(default_factory=dict)
    plan_pause: dict = field(default_factory=dict)
    drain: dict = field(default_factory=dict)
    moved_aside: list = field(default_factory=list)
    named: list = field(default_factory=list)
    heartbeat: dict = field(default_factory=dict)
    #: STO-4: the staging folder swept this tick (`removed`, and an `error` when
    #: the sweep itself could not be made).
    staging: dict = field(default_factory=dict)
    elapsed_ns: int = 0
    refused: dict = field(default_factory=dict)

    def as_dict(self):
        return {name: getattr(self, name) for name in
                ("at", "tick", "adapters", "release", "schema", "env", "spool",
                 "hold", "cap", "backup", "wal", "anchor", "dispatch",
                 "sweep", "figures", "stops",
                 "bootstrap", "sessions", "pages", "incidents", "turns",
                 "standing",
                 "closure_drift", "planner", "alarm", "conditions", "drain",
                 "moved_aside", "named", "heartbeat", "asks", "closing",
                 "staging", "elapsed_ns", "refused")}


def _path(config, name, required):
    value = config.get(name)
    if value in (None, ""):
        if required:
            raise GovRefused("config", ifc.ARGUMENT_MISSING, "no %r" % name)
        return None
    if not isinstance(value, str) or not os.path.isabs(value):
        raise GovRefused("config", ifc.ARGUMENT_MISSING,
                         "%r is not an absolute path: %r" % (name, value))
    return value


class Governor:
    """The governor of one project: its mutex, its adapters, its one tick."""

    def __init__(self, config, *, at=None, adapters=None, wait=None,
                 lock=None, kernel=None, config_path=None):
        if not isinstance(config, dict):
            raise GovRefused("config", ifc.ARGUMENT_MISSING,
                             "the configuration is an object")
        unknown = sorted(set(config) - set(CONFIG_REQUIRED)
                         - set(CONFIG_OPTIONAL))
        if unknown:
            raise GovRefused("config", ifc.REQUEST_INVALID,
                             "unknown configuration key(s) %s" % unknown)
        # LED-1 R24: the store in force is the one the release record names,
        # and the record is the one file a switch replaces. A start given the
        # configuration of another release reads the record, sees that it names
        # another configuration, and refuses: the release, its configuration
        # and its store move together, or none of them does (Y-3).
        try:
            in_force = state_service.authorized_record(config=config)
            store = state_service.store_path(config=config)
        except ifc.InterfaceRefused as exc:
            raise GovRefused("config", exc.code, exc.detail) from None
        if in_force is not None and in_force.get("config") and config_path:
            given = os.path.normcase(os.path.realpath(os.path.abspath(
                os.fspath(config_path))))
            named = os.path.normcase(os.path.realpath(os.path.abspath(
                in_force["config"])))
            if given != named:
                raise GovRefused(
                    "start", ifc.POLICY_REFUSED,
                    "the release record in force names the configuration %s, "
                    "and this start was given %s: another release is in force"
                    % (in_force["config"], config_path))
        # the fake family's stand-ins are a test means, never a shipped target's:
        # a config that names one beside another family is refused here, so no
        # real governor can be pointed at a stand-in by a key
        family = config.get("adapters")
        name = family.get("family") if isinstance(family, dict) else family
        if str(name) != "fake":
            fake = [key for key in FAKE_KEYS if key in config]
            if fake:
                raise GovRefused(
                    "config", ifc.REQUEST_INVALID,
                    "the fake family's key(s) %s are refused for adapters %r: a "
                    "test stand-in is not a shipped target's" % (fake, name))
        self.config = dict(config)
        self.db = _path({"db": str(store)}, "db", True)
        self.spool = _path(config, "spool", True)
        self.state = _path(config, "state", True)
        self.custody = _path(config, "custody", True)
        self.gov = _path(config, "gov", True)
        self.manifest = _path(config, "manifest", True)
        self.authorized = _path(config, "authorized", True)
        self.sessions_root = _path(config, "sessions", False)
        self.page_ticket = config.get("page_ticket")
        # the beat has its own issue: putting it on the page issue would make
        # every "one page per condition" reading of that channel wrong
        self.heartbeat_ticket = config.get("heartbeat_ticket")
        self.retry_config = config.get("retry") if isinstance(
            config.get("retry"), dict) else {}
        # BC-1: the target's base is normalised once, here where the config's
        # targets are loaded, so every reader after this one sees the bare
        # branch name; a spelling no branch name can be read from refuses the
        # configuration by name instead of being carried to the owner channel.
        import targets as targets_module
        try:
            self.targets = targets_module.load_all(config.get("targets") or (),
                                                   call="config")
        except targets_module.TargetRefused as exc:
            raise GovRefused("config", exc.code, exc.detail) from None
        self.cap_config = config.get("cap")
        self.policy = config.get("policy")
        # AJ-1: the first tick a schema change runs on the copy is a rehearsal.
        # It is the probe configuration's one switch; the two doors every act
        # leaves through -- the remote writer (the outbound gate) and the
        # session host adapter -- ask it, and no stage does.
        rehearsal = config.get("rehearsal")
        if rehearsal is not None and not isinstance(rehearsal, bool):
            raise GovRefused("config", ifc.REQUEST_INVALID,
                             "rehearsal is a JSON boolean, not %r"
                             % (type(rehearsal).__name__,))
        self.rehearsal = bool(rehearsal)
        # WIRE-D: the checkout git proves a tree from where the host states none
        self.checkout = config.get("repo_checkout")
        self.seat_table = config.get("seats")
        self.lock_path = config.get("lock")
        self.installed = bool(config.get("installed"))
        # S7b-3: the hour's backup and the log's ceiling are the configuration's
        # numbers, read once at start so a bad one refuses the governor here and
        # not on a tick that has already written
        import backups as backups_module
        import wal as wal_module
        try:
            self.backup_interval = backups_module.interval_of(config)
            self.backups_folder = backups_module.folder_of(config, self.db)
            self.wal_ceiling = wal_module.ceiling_of(config)
            self.read_bound = wal_module.read_bound_of(config)
        except (backups_module.BackupTickRefused, wal_module.WalRefused) as exc:
            raise GovRefused("config", exc.code, exc.detail) from None
        self._clock = clock.Clock(at)
        self._wait = wait
        self._ledger = None
        self._leases = None
        self._meter = None
        self._register = None
        self._writer = None
        self._gate = None
        #: Conditions opened in the current tick (K1): never closed by that tick.
        self._conditions_seen = []
        self._raw_tracker = None
        self._raw_code_host = None
        #: The copy a first tick reads is not the state root in force; its
        #: start takes a lock of its own (`lock_root`) while the installer keeps
        #: the root's, so no second run can land in the window (Y-4).
        self.lock_root = config.get("lock_root") or self.state
        self._train_proc = None
        self.lock = lock or GovernorLock(self.lock_root, kernel=kernel)
        if not self.lock.acquire():
            raise GovRefused(
                "start", ifc.LEASE_HELD,
                "another governor holds %s on this state root; one governor at "
                "a time" % self.lock.name)
        try:
            self.adapters = adapters or adapters_module.build(
                config.get("adapters"), leases=None, config=self.config,
                wait=wait)
        except adapters_module.AdapterRefused as exc:
            self.lock.release()
            raise GovRefused("start", exc.code, exc.detail) from None
        self._raw_tracker = self.adapters.tracker
        self._raw_code_host = self.adapters.code_host
        self.host = self.adapters.session_host
        self._wire_seats()
        self._wire_checks()
        # STO-4: the start sweeps this project's own staging folder too, so a
        # close killed under a previous governor leaves nothing behind for ever
        self._sweep_staging()

    def _sweep_staging(self):
        """STO-4: this project's staging folder, swept of dead closes' files.

        Only this project's folder (`<custody>/.staging`), only files no close of
        this process is writing now, and only ones older than
        `owner_count.STAGING_AGE_S`: a live close in another process is left
        alone. A sweep that cannot be made is named, never fatal to the tick.
        """
        try:
            import owner_count
            return {"removed": owner_count.sweep_staging(self.custody)}
        except Exception as exc:               # noqa: BLE001 - named, not fatal
            return {"removed": [], "error": "%s: %s" % (
                type(exc).__name__, str(exc)[:200])}

    def _wire_seats(self):
        """S7a-C's seat table, when this config carries one (P5 into P2).

        The tick asks `gov.hook("seats")` for every start; without this the hook
        is whatever a stand-in registered. A config that names a table gets the
        real verdict, and a table that does not read refuses the start with its
        own code — a seat nobody can read is not a seat.
        """
        if self.seat_table is None:
            return None
        import gov
        try:
            import seats as seats_module
            table = seats_module.Table.from_config(self.seat_table)
            return seats_module.install(table, governor=self)
        except Exception as exc:               # noqa: BLE001 - one typed refusal
            # a config that names a table means it: a table nobody can read is
            # not replaced by a stand-in somebody registered earlier
            self.lock.release()
            raise GovRefused("start", getattr(exc, "code", None)
                             or ifc.SCHEMA_REFUSED,
                             "the seat table cannot be read: %s: %s"
                             % (type(exc).__name__, str(exc)[:400])) from None

    def _wire_checks(self):
        """WIRE-A: the checks the plan says the governor enforces (CFG-1 project).

        The configuration names the project (`project`); with one, `gov/wiring.py`
        registers the plan seam and the tick reads the board, the settings and the
        anchor through it. Without one the governor wires none of them and says so
        in its report — a check nobody's config asked for is not silently skipped.
        """
        if self.config.get("project") is None:
            return None
        try:
            import wiring as wiring_module
            return wiring_module.install(self)
        except Exception as exc:               # noqa: BLE001 - one typed refusal
            self.lock.release()
            raise GovRefused("start", getattr(exc, "code", None)
                             or ifc.SCHEMA_REFUSED,
                             "the project's checks cannot be wired: %s: %s"
                             % (type(exc).__name__, str(exc)[:400])) from None

    # -- the pieces --------------------------------------------------------
    def now(self, at=None):
        return self._clock(at)

    def _store(self):
        if self._ledger is None:
            self._ledger = ledger_module.Ledger.open(self.db)
        return self._ledger

    def store(self):
        return self._store()

    def leases(self):
        if self._leases is None:
            # the store resolves a session scope's folder against the same
            # declared roots the class sweep and its locked move read, so a
            # sessions root named only by the config still protects its leases
            # (S4-O40 AE-5)
            import sweep_classes
            self._leases = leases_module.LeaseStore(
                self.db, clock=self.now,
                environ=sweep_classes.declared_environment(self))
        return self._leases

    def register(self):
        if self._register is None:
            import grant_register
            self._register = grant_register.AuthorityRegister(
                self._store(), clock=clock.plain)
        return self._register

    def meter(self):
        if self._meter is None and self.cap_config is not None:
            body = dict(self.cap_config)
            # N1: no settle override. The meter's 300 s window is the ruling's,
            # and it is what keeps a start that has not claimed its RAM yet out
            # of the next reading's room; the reading itself counts only the
            # slots older than that window in the provider term.
            body.setdefault("max_reading_age_seconds", 60)
            self._meter = cap_meter.CapMeter(self.db, self.leases(), body,
                                             clock=self.now)
        return self._meter

    def writer(self):
        if self._writer is None and self.repo and self.page_policy:
            self._writer = remote_writes.RemoteWriter(
                self.db, lane="governor", policy=self.page_policy,
                repo=self.repo, gate=self.gate(),
                owner_account=self.owner_account())
        return self._writer

    def owner_account(self):
        """The tracker account the project names as the owner, or "" (LED-4#0).

        Under one login the credential is the owner's own account, and the drift
        then cannot tell a keyless object of ours from the owner's: it says that
        once instead of flagging every ordinary owner comment. Reads the project
        the governor already loaded; no platform call and no config word of ours.
        """
        try:
            import owner_channel
            return owner_channel.accounts(self)[0] or ""
        except Exception:                      # noqa: BLE001 - no name, no owner
            return ""

    def gate(self):
        """The gate that wraps the raw adapter, built once the store answers."""
        if self._gate is None:
            self._gate = outbound_gate.OutboundGate(
                conn=self._store().connection(), lane="governor",
                policy=self.page_policy, rehearsal=self.rehearsal)
        return self._gate

    @property
    def tracker(self):
        """The gated tracker: every call here goes through the gate."""
        if self._raw_tracker is None:
            return None
        return self.gate().gated_tracker(self._raw_tracker)

    @property
    def code_host(self):
        if self._raw_code_host is None:
            return None
        return self.gate().gated_code_host(self._raw_code_host)

    @property
    def repo(self):
        first = self.targets[0] if isinstance(self.targets, (list, tuple)) \
            and self.targets else None
        return (first or {}).get("repo") if isinstance(first, dict) else None

    @property
    def page_policy(self):
        if self.policy is not None:
            return self.policy
        first = self.targets[0] if isinstance(self.targets, (list, tuple)) \
            and self.targets else None
        return (first or {}).get("data_policy") if isinstance(first, dict) \
            else None

    def wait_train(self):
        """A single tick stays until the train it started ends, or its limit.

        The train dies with this process (the kill-on-close job), so an exit
        right after the start would end every run a scheduled tick begins.
        """
        if self._train_proc is None:
            return
        train = (self.config.get("bar") or {}).get("train") or {}
        try:
            self._train_proc.wait(timeout=float(train.get("timeout_s") or 300))
        except subprocess.TimeoutExpired:
            import train as train_module
            train_module.note_timeout(self.state)      # and the exit ends it

    def close(self):
        try:
            import wiring as wiring_module
            wiring_module.uninstall(self)
        except Exception:                      # noqa: BLE001 - closing anyway
            pass
        fake = getattr(self.host, "fake", None)
        if fake is not None:
            try:
                fake.stop()
            except Exception:
                pass
        for handle in (self._meter, self._leases, self._register, self._writer):
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass
        if self._ledger is not None:
            self._ledger.close()
        self._meter = self._leases = self._register = self._writer = None
        self._ledger = None
        self._gate = None
        self.lock.release()

    # -- the tick ----------------------------------------------------------
    def run_tick(self):
        started = time.perf_counter_ns()
        report = TickReport(at=self.now())
        report.adapters = self.adapters.as_dict()
        try:
            self._tick(report)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:               # noqa: BLE001 - one named refusal
            # W8: every stage of the tick is behind a boundary inside it; what
            # still escapes is this tick's own named failure, recorded where a
            # record can be written, never a traceback out of the loop
            code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
            report.refused = {"call": getattr(exc, "call", "tick"),
                              "code": code, "detail": "%s: %s"
                                        % (type(exc).__name__, str(exc)[:1800])}
            self._recover(report, code)
        finally:
            report.elapsed_ns = time.perf_counter_ns() - started
        if report.refused:
            raise GovRefused(report.refused["call"], report.refused["code"],
                             report.refused["detail"], report=report)
        return report

    def _tick(self, report):
        report.env = self._environment()
        # STO-4: a close killed between staging and its outcome leaves a file in
        # this project's own staging folder and nothing else would remove it
        report.staging = self._sweep_staging()
        self._conditions_seen = []
        try:
            self._store()
        except state_schema.SchemaRefused as exc:
            report.schema = {"state": "refused", "code": exc.code}
            report.pages.append(self._page_unreadable(exc.code, at=report.at))
            report.refused = {"call": "open", "code": ifc.SCHEMA_REFUSED,
                              "detail": str(exc)[:2000]}
            return
        report.schema = {"state": "opened",
                         "control_version": state_schema.CONTROL_VERSION}
        self._wire_host()
        report.drain = pages.drain(self.state, self._store().connection(),
                                   self._store(), at=report.at)
        report.moved_aside.extend(report.drain.get("moved_aside", []))
        comparison, authorized = self._release(report)
        report.release = dict(comparison.as_dict(), authorized=authorized)
        seen = []
        if self.installed and not comparison.inside:
            comparison = comparison._replace(ok=False)
        if not comparison.ok:
            seen.append(self._release_condition(comparison, report))
        else:
            report.conditions.append({"state": "clear", "code": "release_changed"})
        report.spool = self._spool(report)
        # the landed-tree record, before the holds: what the base branch holds
        # now is a fact the hold and the item receipts both read (TICK-B's and
        # RECEIPT's stages, one order -- see docs/steps/WIRE-C.md)
        import at_receipts as at_receipts_module
        report.at_receipts = at_receipts_module.stage(self, report, at=report.at)
        # SES-1: the handover list is taken over **before** anything reads the
        # sessions table -- the holds, the turn end and the dispatch: the row a
        # handover created exists before a stop, a wake or a start looks for it
        report.bootstrap = self._bootstrap(report)
        report.stops = self._stops(report)
        report.hold = self._holds(report)
        seen.extend(report.hold.pop("_conditions", []))
        report.cap = self._cap()
        report.incidents = self._incidents(report)
        report.owner = owner_channel.stage(self, report=report,
                                          at=report.at)   # AUT-2: the owner's act
        import council_gate
        council_gate.reset_cache(self)
        report.standing = standing_rules.read(self, report, at=report.at)
        import plan_pause
        report.plan_pause = plan_pause.stage(self, report, at=report.at)
        # the turn end runs **before** the dispatch: a turn's own record decides
        # what the lane is told once, and a turn the scan has not seen gets no
        # wake this tick (one answer per ended turn, decided in one place)
        report.turns = self._turns(report)
        # GOV-4 (#3): the end of a cancel is written only after the turns of its
        # sessions were swept and settled — the sweep reads it as still open
        report.stops["settled"] = self._stop_ends(report)
        # AUT-3#1: the owner's directive is recorded before the start decision,
        # so this tick's dispatch names it unwritten; the next tick writes it
        # back, marks it, and starts the ticket
        import directive_writeback
        report.directive_writeback = directive_writeback.stage(
            self, report, at=report.at)
        report.dispatch = self._dispatch(comparison, report)
        report.planner = self._planner(report)
        report.alarm = self._alarm(report)
        report.closure_drift = self._closure_drift(report)
        seen.extend(report.dispatch.pop("_conditions", []))
        import receipts as receipts_module
        report.receipts = receipts_module.stage(self, report, at=report.at)
        import item_receipts as item_receipts_module
        report.item_receipts = item_receipts_module.stage(self, report,
                                                          at=report.at)
        report.bar = self._bar(report)
        report.sweep = self._sweep()
        report.sessions = self._sessions(report)
        report.asks = self._asks(report)
        report.closing = closing.stage(self, report, at=report.at)
        # J3: everything that writes has written; then the backup, the log's
        # ceiling, the record that names them, the board, and the two beats
        report.backup = self._backup(report)
        report.wal = self._wal(report)
        if report.wal.get("entity"):
            seen.append(report.wal["entity"])
        report.anchor = self._anchor(report)
        report.figures = self._figures(report)
        # K1: the conditions these last stages opened are kept for this tick too
        seen.extend(report.conditions_seen)
        seen.extend(self._conditions_seen)
        report.tick = self._tick_number()
        closed = pages.clear_conditions(self._store(), self._store().connection(),
                                        set(seen),
                                        blind=report.conditions_blind,
                                        at=report.at)
        if report.conditions_blind:
            report.conditions.append({"state": "blind",
                                      "entities": list(report.conditions_blind)})
        if closed:
            report.conditions.append({"state": "closed", "entities": closed})
        self._record(report)
        self._publish()
        report.heartbeat = self._heartbeat(report)

    def _wire_host(self):
        """The slot gate the adapter takes its slot through is the meter (GOV-6)."""
        host = self.host
        if host is None:
            return
        if getattr(host, "conn", None) is None:
            host.conn = self._store().connection()
        if getattr(host, "slots", None) is not None:
            return
        if self.meter() is None:
            return
        import caps
        try:
            host.slots = caps.SlotGate(self.meter())
        except caps.CapsRefused:
            host.slots = None

    def _environment(self):
        """STO-1 R22 and [4]: no bytecode is written, and none is read but source.

        The three questions — a prefix with writing on, a prefix that holds
        files, no prefix at all — are `py_start.check`'s, the same answers the
        dead-man's start gets; this method only raises them for the tick (its own
        call, code and text) and reports the state. `-B` stops the interpreter
        *writing* bytecode; it does not stop it **reading** a `__pycache__` entry
        beside a module whose header matches the source, so the shipped start
        names a prefix nothing has written. A start with **no** prefix is a named
        state in the report — `no_bytecode_prefix` — and never a silence.
        """
        import py_start
        state, code, why = py_start.check(self.manifest)
        if state == "refused":
            raise GovRefused("environment", code, why)
        if state == "unstarted":
            # in-process there is no start to refuse: the report names the state
            state, why = py_start.NO_PREFIX_STATE, why
        prefix = getattr(sys, "pycache_prefix", None) or \
            os.environ.get("PYTHONPYCACHEPREFIX")
        sys.dont_write_bytecode = True
        return {"dont_write": True,
                "pycache_prefix": str(prefix) if prefix else None,
                "bytecode": state, "why": why or ""}

    def _release(self, report):
        manifest = release_module.read_manifest(self.manifest)
        where = release_module.release_folder(self.manifest)
        comparison = release_module.compare(manifest, where, at=report.at,
                                            running=os.path.dirname(_HERE))
        authorized = release_module.read_authorized(self.authorized)
        release_module.authorize(comparison, authorized)
        return comparison, authorized

    def _release_condition(self, comparison, report):
        digest = pages.digest_of(
            [("revision", comparison.revision)]
            + sorted((name, digest) for name, digest in comparison.seen))
        body = ("The governor's installed release no longer matches its "
                "manifest (%d changed, %d missing, %d unreadable, %d extra). "
                "Dispatch stops until it is installed again."
                % (len(comparison.changed), len(comparison.missing),
                   len(comparison.failed), len(comparison.extra)))
        entry = self._page("release_changed", digest, body, report,
                           at=report.at)
        report.pages.append(entry)
        report.conditions.append({"state": "open",
                                  "code": "release_changed",
                                  "key": entry.get("key")})
        return entry.get("entity", "")

    def _spool(self, report=None):
        """The spool's requests; `cancel` ends a lane, `child` opens a child
        session, and the operator's `decide-grant` / `condition-met` are the
        register's own acts."""
        import child_sessions
        import operator_verbs
        import reasons as reasons_module
        import relay_verb
        import upkeep
        commands = state_commands.StateCommands(
            self.db, self.spool, self.state, ledger=self._store(),
            register=self.register(), leases=self.leases(),
            writer=self.writer(), adapter=self.tracker, tracker=self.tracker,
            handlers={"cancel": upkeep.cancel(self, report, at=self.now()),
                      relay_verb.VERB: relay_verb.handler(
                          self, report, at=self.now()),
                      relay_verb.RESOLVE: relay_verb.resolve(
                          self, report, at=self.now()),
                      reasons_module.WATCH_VERB: reasons_module.watch_handler(
                          self, report, at=self.now()),
                      operator_verbs.VERB: operator_verbs.decide_grant(
                          self, report, at=self.now()),
                      operator_verbs.CONDITION: operator_verbs.condition_met(
                          self, report, at=self.now()),
                      child_sessions.VERB: child_sessions.handler(
                          self, report, at=self.now())})
        try:
            answers, named = commands.take()
            # R-3: the report is JSON, and the queue's own (sid, request) pairs
            # become plain lists here, at the report's boundary, so a held act
            # never kills the tick that names it
            held = [list(one) for one in
                    (getattr(commands, "held", ()) or ())]
        finally:
            commands.close()
        # a `child` request is opened after the spool's own transaction: the
        # lease and the create are their own writes (the handler only records
        # the intent), so nothing here holds two connections at once
        opened = child_sessions.open_pending(self, report, at=self.now())
        return {"answers": len(answers), "named": named, "held": held,
                "children": opened}

    def _stops(self, report):
        """GOV-4: every open stop takes its next pass; the tick never waits."""
        import upkeep
        try:
            return upkeep.stops(self, report, at=report.at)
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}

    def _holds(self, report):
        import dispatch
        return dispatch.holds(self, report, at=report.at)

    def _stop_ends(self, report):
        """GOV-4: a cancel's end, after its turns were swept and settled."""
        import upkeep
        try:
            return upkeep.settle_ends(self, report, at=report.at)
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}

    def _figures(self, report):
        """OPS-1's five figures and GOV-5's usage, written from what the tick saw."""
        import upkeep
        try:
            return upkeep.figures(self, report, at=report.at)
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}

    def _anchor(self, report):
        """LED-1: the chain head, posted once a day (WIRE-E through upkeep)."""
        import upkeep
        try:
            return upkeep.anchor(self, at=report.at, report=report)
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}

    def _cap(self):
        meter = self.meter()
        if meter is None:
            return {"state": "not_configured"}
        try:
            reading = reading_now(self.state, self.leases(),
                                  self.host, self.page_policy,
                                  settle_seconds=meter.config["settle_seconds"],
                                  now=self.now())
            meter.record_reading(reading, at=self.now())
            tick = meter.tick(now=self.now())
        except ifc.InterfaceRefused as exc:
            return {"state": "refused", "code": exc.code, "detail": exc.detail}
        except Exception as exc:               # noqa: BLE001 - one named fault
            # STO-4 r18: a reading that fails for a type nobody listed is the
            # cap's named fault, not the end of the tick
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or type(exc).__name__,
                    "detail": str(exc)[:300]}
        body = tick.as_dict()
        body["state"] = "held"
        body["reading"] = reading
        return body

    def _dispatch(self, comparison, report):
        import dispatch
        return dispatch.tick(self, report, comparison, at=report.at)

    def _closure_drift(self, report):
        """WIRE-A: CLO-4 — the board's Done drift, one read, one report."""
        import dispatch
        import wiring
        ok, answer = dispatch._guarded("closure_drift", wiring.closure_drift,
                                       self, report, at=report.at)
        if not ok or (isinstance(answer, dict)
                      and answer.get("state") in ("unknown", "unreadable",
                                                  "refused")):
            # READ7-B: the drift read did not answer this tick, so its conditions
            # are not cured; keep them open
            conn = self._store().connection()
            for one in pages.open_conditions(conn):
                if not str(one.get("code") or "").startswith("closure_drift_"):
                    continue
                if one["entity"] not in report.conditions_blind:
                    report.conditions_blind.append(one["entity"])
            if not ok:
                report.named.append(answer.as_dict())
                return {"state": "refused", "code": answer.code}
            return answer
        if ok:
            answer = answer or {"state": "not_configured"}
            for kind in answer.get("new_flags") or ():
                rows = [one for one in answer.get("rows") or ()
                        if one.get("kind") == kind]
                dispatch.page_condition(
                    self, report, "closure_drift_%s" % kind,
                    [("project", (answer.get("config") or "")),
                     ("tickets", ",".join(sorted(str(one.get("ticket"))
                                                 for one in rows)))],
                    "The board and the ledger disagree (%s): %s. The governor "
                    "reports it in the tick that read both (CLO-4)."
                    % (kind, ", ".join(sorted({str(one.get("ticket"))
                                               for one in rows}))), report.at)
            return answer
        report.named.append(answer.as_dict())
        return {"state": "refused", "code": answer.code}

    def _planner(self, report):
        """PLN-2: one step for every draft request the ledger holds (WIRE-B)."""
        import planner
        try:
            return planner.run(self, report, at=report.at)
        except planner.PlannerRefused as exc:
            return {"state": "refused", "code": exc.code, "detail": exc.detail}
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or type(exc).__name__, "detail": str(exc)[:300]}

    def _alarm(self, report):
        """R4/R12 on the tick's own counters: one page condition each (WIRE-B)."""
        import alarm
        return alarm.check(self, report, at=report.at)

    def _turns(self, report):
        """WIRE-A/E: the turn end, one call (gov/turns.py): record, then wake.

        The record is one `turn_check` event per (session, turn); the wake is
        swept from those records, so nothing is woken twice and a kill between
        the two loses nothing (GOV-2, GOV-3). A wake written down before its
        prompt is settled **first** (BD-3): a tick that finds one open asks the
        host whether it landed before any turn of that lane is judged.
        """
        import dispatch
        import turns
        ok, settled = dispatch._guarded("wake intents",
                                        dispatch.settle_wake_intents, self,
                                        report, at=report.at)
        if not ok:
            report.named.append(settled.as_dict())
            settled = {"state": "named", "open": [], "named": []}
        ok, answer = dispatch._guarded("turns", turns.turn_end, self, report,
                                       at=report.at,
                                       unjudged=settled.get("open") or ())
        if not ok:
            report.named.append(answer.as_dict())
            answer = {"state": "named", "turns": [], "code": answer.code}
        answer["wake_intents"] = settled
        return answer

    def _asks(self, report):
        """The open Done asks, each made when it can be (W9); a fault is named."""
        import dispatch
        ok, answer = dispatch._guarded("asks", dispatch.settle_asks, self,
                                       at=report.at)
        if ok:
            return answer
        report.named.append(answer.as_dict())
        return {"made": [], "waiting": [], "code": answer.code}

    def _bar(self, report):
        """The bar's seam (S5): the drift read and one decide per open PR.

        The hook is whatever `gov.register("bar", ...)` holds — S7a builds none,
        and a governor whose config names a bar block installs one at start
        (`gov/bar_hook.py`). A hook that raises is this tick's named failure and
        nothing of the bar is claimed.
        """
        import gov
        call = None
        if self.config.get("bar"):
            import bar_hook
            hook = bar_hook.build(self.config, host=self.code_host,
                                  writer=self.writer(), state_root=self.state,
                                  gate=self.gate(), page=self._bar_page(),
                                  posted=self._bar_posted(),
                                  conn=self._store().connection(),
                                  ledger=self._ledger, repository=self.repo)
            if hook is not None:
                gov.register("bar", hook.tick)
                call = hook.tick
                # the hook is built anew each tick; the train it started is not
                hook._train_proc = self._train_proc
        if call is None:
            return {"state": "absent"}
        try:
            out = call(self, report, now=report.at)
        finally:
            if self.config.get("bar") and hook is not None:
                self._train_proc = hook._train_proc
        out = out if isinstance(out, dict) else {"state": "called"}
        # READ7-B: the drift's own answer says whether every reading it made was
        # answered. A settings/restriction read that failed is not a cure: the
        # conditions it would have closed stay open for this tick.
        drift = out.get("drift") if isinstance(out.get("drift"), dict) else {}
        codes = [str(one) for one in (drift.get("codes") or ())]
        unread = [code for code in codes
                  if code.endswith("_unknown") or code.endswith("_unread")
                  or code.endswith("unreadable")]
        if unread:
            conn = self._store().connection()
            for one in pages.open_conditions(conn, code=None):
                prefix = str(one.get("code") or "").split("_")[0]
                if prefix not in ("setting", "tag", "required"):
                    continue
                if one["entity"] not in report.conditions_blind:
                    report.conditions_blind.append(one["entity"])
            out["conditions_blind"] = list(unread)
        return out

    def _bar_page(self):
        """The governor's own page path: one comment per condition, read back."""
        if not self.page_ticket:
            return None

        def page(reason, key):
            return pages.page(self._store(), self._store().connection(),
                              self.writer(), self.tracker,
                              ticket=self.page_ticket, key=key,
                              code=reason.code, text=reason.text(),
                              state_root=self.state)
        return page

    def _bar_posted(self):
        def posted(key):
            return pages.posted(self._store().connection(),
                                "page:%s" % key) is not None
        return posted

    def _sweep(self):
        # STO-1 (S4-O40 AE-2): the restore check stands at the head of the whole
        # sweep stage, the `.trash` deletion included: the delete is the one
        # destructive step before `sweep_classes.run`, and it obeys the same
        # marker as the class sweep.
        import sweep_classes
        gate = sweep_classes.restore_gate(self)
        if gate is not None:
            return {"state": "held", "code": gate.get("code"),
                    "detail": gate.get("detail"), "removed": [],
                    "classes": gate}
        try:
            removed = self.leases().sweep_trash(KEEP_TRASH_DAYS)
        except ifc.InterfaceRefused as exc:
            return {"state": "held", "code": exc.code,
                    "detail": "the lease store cannot be read"}
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "held", "code": getattr(exc, "code", None)
                    or type(exc).__name__, "detail": str(exc)[:300]}
        # STO-1 (S4-O10): the class sweep the plan asks for, over wt/, cache/,
        # sessions/ and sandbox/ -- moved to .trash first, refusals named
        try:
            classes = sweep_classes.run(self)
        except Exception as exc:               # noqa: BLE001 - named, not fatal
            classes = {"state": "held", "code": getattr(exc, "code", None)
                       or type(exc).__name__, "detail": str(exc)[:300],
                       "moved": [], "kept": [], "named": [], "roots": []}
        return {"state": "swept", "removed": list(removed or ()),
                "classes": classes}

    # -- S7b-3: the hour's backup and the log's ceiling ---------------------
    def _backup(self, report):
        """The hour's backup (S7b): taken when due, named when it cannot be.

        M2: a refused folder is not only a line in the record. When the newest
        good backup (or, with none, the store's first tick) is older than two
        intervals, the tick pages once through the condition path; the next
        backup taken stops calling the page and the condition closes.
        """
        import backups
        import dispatch
        import os
        import quota
        try:
            # RULES/GOV-6 (plan 3.4, row 141): the governor's own growing write
            # asks its class cap before it is made; a refusal is named, never a
            # half-written backup
            quota.require_write("custody_total",
                                _folder_bytes(self.backups_folder),
                                os.path.getsize(self.db))
        except quota.QuotaRefused as exc:
            return {"state": backups.REFUSED, "at": report.at,
                    "code": ifc.POLICY_REFUSED,
                    "detail": "the backup would exceed custody_total: %s"
                              % (exc,)}
        try:
            body = backups.hour(self._store(), self._store().connection(),
                                self.backups_folder, self.backup_interval,
                                at=report.at)
        except Exception as exc:                  # noqa: BLE001 - one named fault
            body = {"state": backups.REFUSED, "at": report.at,
                    "code": getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        # N2: both kinds of refusal — the answer and the raised fault — go
        # through the same overdue check
        if body.get("state") == backups.REFUSED:
            age = self._evidence_age(report.at)
            body["evidence_age_seconds"] = age
            if age is not None and self.backup_interval and \
                    age > 2 * self.backup_interval:
                body["page"] = dispatch.page_condition(
                    self, report, "backup_stale",
                    [("interval", self.backup_interval)],
                    "No backup has been taken for %d s (two intervals are %d s) "
                    "and this tick's backup was refused (%s). The condition "
                    "closes with the next backup taken."
                    % (age, 2 * self.backup_interval, body.get("code")),
                    report.at)
        return body

    def _evidence_age(self, at):
        """Seconds since the newest good backup, or the store's first tick."""
        import backups
        import host_log
        conn = self._store().connection()
        newest = backups.last(conn)
        stamp = newest["at"] if newest is not None else None
        if not stamp:
            row = conn.execute(
                "SELECT MIN(at) AS at FROM events WHERE entity_type='tick'"
            ).fetchone()
            stamp = row["at"] if row is not None else None
        now = host_log.parse_time(clock.now(at))
        then = host_log.parse_time(stamp or "")
        if now is None or then is None:
            return None
        return int((now - then).total_seconds())

    def _wal(self, report):
        """The log against its ceiling (S7b): cut, held, or named and paged.

        M2: an answer of `refused` pages through the condition path, once per
        ceiling; a readable answer stops calling it and the condition closes.
        M1: the ceiling is always a number — the configuration's, or the default
        the record names.
        """
        import dispatch
        import wal as wal_module
        try:
            body = wal_module.check(self._store(), self.wal_ceiling,
                                    at=report.at,
                                    holders=wal_module.open_readers())
        except Exception as exc:                  # noqa: BLE001 - one named fault
            body = {"state": wal_module.REFUSED, "bytes": None,
                    "ceiling": self.wal_ceiling,
                    "code": getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        body["ceiling_source"] = wal_module.ceiling_source(self.config)
        body["read_bound_seconds"] = self.read_bound
        if body.get("state") == wal_module.REFUSED:
            body["page"] = dispatch.page_condition(
                self, report, wal_module.UNREADABLE_CODE,
                [("ceiling", self.wal_ceiling)],
                wal_module.UNREADABLE_TEXT % (body.get("code"),), report.at)
        if body.get("state") in (wal_module.HELD, wal_module.OVER):
            # one condition for one ceiling: no size, no count, no path in the key
            digest = pages.digest_of([("ceiling", body["ceiling"])])
            body["entity"] = "%s:%s" % (wal_module.PAGE_CODE, digest[:16])
            body["page"] = dispatch.page_condition(
                self, report, wal_module.PAGE_CODE,
                [("ceiling", body["ceiling"])],
                wal_module.PAGE_TEXT + _holder_line(body.get("holders")),
                report.at)
        return body

    # -- the pages ---------------------------------------------------------
    def _page(self, code, digest, body, report, *, at=None, parts=None):
        """One page for one condition; the ledger and the spill are looked at first."""
        ticket = self.page_ticket
        if not isinstance(ticket, str) or not ticket.strip():
            return {"state": "not_configured", "code": code}
        opened = pages.open_condition(self._store(), self._store().connection(),
                                      code, digest, at=at, parts=parts)
        # K1: a condition opened in this tick must not be closed by this tick's
        # own clear, whatever report the caller passed (the seat's page uses its
        # own). The list is reset at the start of every tick.
        self._conditions_seen.append(opened["entity"])
        entry = {"code": code, "key": opened["key"],
                 "entity": opened["entity"], "occurrence": opened["occurrence"]}
        try:
            done = pages.page(self._store(), self._store().connection(),
                              self.writer(), self.tracker, ticket=ticket,
                              key=opened["key"], code=code, text=body, at=at,
                              state_root=self.state)
        except (pages.PageRefused, remote_writes.RemoteWriteRefused,
                ifc.InterfaceRefused) as exc:
            entry.update(state="refused",
                         code_=getattr(exc, "code", type(exc).__name__),
                         detail=str(exc)[:600])
            report.named.append({"page": opened["key"],
                                 "code": entry["code_"]})
            return entry
        except Exception as exc:               # noqa: BLE001 - one named fault
            # STO-4 r18: a page that fails for a type nobody listed is a named
            # fault of this page, not the end of the tick: the stage that asked
            # for the page has its own answer to give.
            entry.update(state="refused",
                         code_=getattr(exc, "code", None)
                         or type(exc).__name__,
                         detail=str(exc)[:600])
            report.named.append({"page": opened["key"],
                                 "code": entry["code_"]})
            return entry
        entry.update(done.as_dict())
        return entry

    def _page_unreadable(self, code, *, at=None):
        """The store cannot be read: the raw tracker and the scan, text constant."""
        if self.rehearsal:
            # AJ-1: this page is the one write that goes around the gate; a
            # rehearsal pages nothing, whatever its copy answers
            return {"state": "refused", "code": "rehearsal",
                    "detail": "the first tick on a copy pages nothing"}
        ticket = self.page_ticket
        if not isinstance(ticket, str) or not ticket.strip():
            return {"state": "not_configured", "code": code}
        # W7: the condition is the refusal and the schema this governor
        # expects — never the store’s path, an hour or a count. Two projects are
        # told apart by the page ticket each one's own config names.
        digest = pages.digest_of([("code", code),
                                  ("control_version",
                                   state_schema.CONTROL_VERSION)])
        key = pages.key_for(code, digest)
        try:
            done = pages.page_unreadable(
                self.state, self._raw_tracker, ticket=ticket, key=key, code=code,
                at=at, policy=self.page_policy)
        except (pages.PageRefused, ifc.InterfaceRefused) as exc:
            return {"state": "refused", "code": getattr(exc, "code",
                                                        type(exc).__name__),
                    "detail": str(exc)[:600], "key": key}
        except Exception as exc:               # noqa: BLE001 - one named fault
            return {"state": "refused", "code": getattr(exc, "code", None)
                    or type(exc).__name__, "detail": str(exc)[:600], "key": key}
        return dict(done.as_dict(), code=code)

    # -- the record, the board --------------------------------------------
    def _tick_number(self):
        row = self._store().connection().execute(
            "SELECT COALESCE(MAX(tick), 0) FROM snapshots").fetchone()
        return int(row[0] or 0) + 1

    def _previous_revision(self):
        row = self._store().connection().execute(
            "SELECT payload FROM events WHERE entity_type='tick' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["payload"] or "{}").get("release_revision")
        except ValueError:
            return None

    def _record(self, report):
        """The tick record: always written when the store can be read (B8)."""
        number = int(report.tick or self._tick_number())
        report.tick = number
        payload = {"release_revision": report.release.get("revision"),
                   "previous_release_revision": self._previous_revision(),
                   "authorized_revision": report.release.get("authorized"),
                   "comparison": {key: report.release.get(key) for key in
                                  ("revision", "ok", "changed", "missing",
                                   "failed", "extra", "counts", "elapsed_ns",
                                   "at", "inside")},
                   "schema_version": state_schema.CONTROL_VERSION,
                   # OPS-1's restart count: which process ran this tick
                   "instance": (report.env or {}).get("instance"),
                   "adapters": report.adapters,
                   "spool": {key: report.spool.get(key)
                             for key in ("answers", "held")},
                   "hold": {key: report.hold.get(key)
                            for key in ("evaluated", "released", "still_held")},
                   "cap": report.cap.get("state"),
                   "backup": {key: report.backup.get(key) for key in
                              ("state", "interval_seconds", "path", "code",
                               "evidence_age_seconds")},
                   "wal": {key: report.wal.get(key) for key in
                           ("state", "bytes", "ceiling", "ceiling_source",
                            "cut", "code")},
                   "dispatch": report.dispatch.get("state"),
                   "sweep": report.sweep.get("state"),
                   # SES-1: the handover list's one act (or its closed state),
                   # with its findings: the answer is in the tick's own record
                   "bootstrap": {key: report.bootstrap.get(key) for key in
                                 ("state", "code", "digest", "instance",
                                  "imported", "skipped", "rejected",
                                  "unreadable", "named")},
                   "sessions": len(report.sessions),
                   "pages": len(report.pages),
                   "bytecode": report.env,
                   "refused": report.refused or None,
                   "held": [{key: one.get(key) for key in
                             ("lane", "reason_id", "reason_kind", "why",
                              "failure", "detail")}
                            for one in (report.dispatch.get("no_start") or ())
                            if isinstance(one, dict)
                            and one.get("state") == "held"],
                   "named": len(report.named)}
        self._store().append(self._store().connection(), ifc.Event(
            event_id="tick:%d:record" % number, kind="state",
            entity_type="tick", entity_id=str(number), at=report.at,
            payload=payload), 0)
        return number

    def _publish(self):
        commands = state_commands.StateCommands(
            self.db, self.spool, self.state, ledger=self._store(),
            register=self.register(), leases=self.leases(),
            writer=self.writer(), adapter=self.tracker, tracker=self.tracker)
        try:
            commands.publish()
        finally:
            commands.close()

    def _heartbeat(self, report):
        """The end of a completed tick: the local beat, then the tracker's.

        Written last in `_tick`, in the order the join fixed: the local file
        first (this machine's reader), then the tracker's comment (the
        off-machine rule's). Both are best effort: a file that cannot be
        appended (held, full disk) or a tracker that refuses the comment is
        named in the record and **never** fails or refuses a tick that
        completed. A registered seam still answers first and writes neither.
        """
        try:
            import deadman
        except ImportError:
            return {"state": "not_installed"}
        import gov
        call = gov.hook("heartbeat")
        if call is not None:
            body = call(report)
            body = body if isinstance(body, dict) else {"state": "emitted"}
            body.setdefault("local", {"state": "seam"})
            return body
        local = self._local_heartbeat(report, deadman)
        tracker = self._tracker_heartbeat(report, deadman)
        if local.get("state") != "written":
            report.named.append({"heartbeat": "local",
                                 "why": local.get("why") or local.get("state")})
        if tracker.get("state") not in ("written", "not_due", "not_configured"):
            report.named.append({"heartbeat": "tracker",
                                 "why": tracker.get("why") or tracker.get("state")})
        return dict(tracker, local=local)

    def _local_heartbeat(self, report, deadman):
        """One line in `state/heartbeat.jsonl`; a refusal is named, never raised."""
        try:
            record = deadman.write_heartbeat(
                self.state, pid=os.getpid(), stage="tick_complete",
                tick=report.tick, at=report.at)
            return {"state": "written", "at": record.get("ts"),
                    "tick": record.get("tick"),
                    "path": str(deadman.heartbeat_path(self.state))}
        except Exception as exc:               # noqa: BLE001 - named, never raised
            return {"state": "not_written", "why": "%s: %s"
                    % (type(exc).__name__, str(exc)[:200])}

    def _tracker_heartbeat(self, report, deadman):
        """The beat on the tracker's heartbeat issue; never raises (S7b-2).

        K5: the store remembers the last beat this governor wrote, so a tick
        whose window has not passed does not read the issue's comments at all.
        """
        ticket = self.heartbeat_ticket
        if not ticket:
            return {"state": "not_configured", "why": "no heartbeat_ticket"}
        epoch = clock.epoch(report.at)
        if epoch is None:
            return {"state": "not_written", "why": "the tick's own time"}
        try:
            last = self._last_beat_epoch()
            answer = deadman.write_tracker_heartbeat(
                self.tracker, ticket, epoch=epoch, at=report.at,
                pid=os.getpid(), last_epoch=last)
        except Exception as exc:               # noqa: BLE001 - named, never raised
            return {"state": "not_written", "why": "%s: %s"
                    % (type(exc).__name__, str(exc)[:200])}
        if answer.get("state") == "written":
            self._record_beat(answer.get("epoch"), at=report.at)
        return answer

    def _last_beat_epoch(self):
        """The epoch of the last beat this store recorded, or None."""
        try:
            row = self._store().connection().execute(
                "SELECT payload FROM events WHERE entity_type='heartbeat' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
        except Exception:                      # noqa: BLE001 - no store, no memory
            return None
        if row is None:
            return None
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            return None
        value = body.get("epoch") if isinstance(body, dict) else None
        return float(value) if isinstance(value, (int, float)) else None

    def _record_beat(self, epoch, *, at=None):
        """One event: the beat this store wrote (K5's memory, best effort)."""
        try:
            conn = self._store().connection()
            self._store().append(conn, ifc.Event(
                event_id="heartbeat:%.3f" % float(epoch), kind="state",
                entity_type="heartbeat", entity_id="governor", at=clock.now(at),
                payload={"epoch": float(epoch), "at": clock.now(at)}),
                self._store().current_revision(conn, "heartbeat", "governor"))
        except Exception:                      # noqa: BLE001 - a memory, not the beat
            return None
        return {"epoch": float(epoch)}

    def _incidents(self, report):
        """One page per open incident (STO-4; 4.10's third page type).

        An incident holds until the owner closes it, so the condition is the
        incident itself: its own id is the digests' subject, and the ledger's
        page record is what makes a repeat tick, and a restarted governor, say
        nothing more. A store that cannot be read is UNKNOWN and pages nothing —
        the gate refuses the writes, which is where the block is enforced.
        """
        import dispatch
        try:
            import incidents_store
            rows = incidents_store.open_incidents(self._store().connection())
        except Exception as exc:               # noqa: BLE001 - unknown, never "none"
            # READ7-B: an unreadable incident store is not "no incident open": the
            # open-incident conditions stay open, because nothing was read
            for one in pages.open_conditions(self._store().connection(),
                                             code="open_incident"):
                if one["entity"] not in report.conditions_blind:
                    report.conditions_blind.append(one["entity"])
            return {"state": "unknown", "why": "%s: %s"
                    % (type(exc).__name__, str(exc)[:200])}
        paged = []
        for row in rows or ():
            incident = row.get("id") if isinstance(row, dict) else None
            if not incident:
                continue
            lane = row.get("lane") if isinstance(row, dict) else None
            entry = dispatch.page_condition(
                self, report, "open_incident",
                [("incident", str(incident))] + ([("lane", lane)] if lane else []),
                "A scan incident is open and only the owner closes it. Dispatch "
                "to its lane stays refused until the close is recorded.",
                report.at)
            paged.append({"incident": incident,
                          "state": (entry or {}).get("state")})
        return {"state": "read", "open": len(rows or ()), "paged": paged}

    def _recover(self, report, code):
        """After a fault: page where a page is possible, record where it can be."""
        if report.refused.get("call") in ("open", "start"):
            return
        try:
            self._store()
        except Exception:
            page = self._page_unreadable(code, at=report.at)
            report.pages.append(page)
            return
        if code in (ifc.POLICY_REFUSED, ifc.LEASE_HELD, ifc.SCHEMA_REFUSED,
                    ifc.SPOOL_UNREADABLE, ifc.ADAPTER_UNKNOWN):
            report.pages.append(self._page(
                code, pages.digest_of([("fault", code)]),
                "The governor stopped a tick: %s. It starts again on the next "
                "tick." % code, report, at=report.at))
        try:
            report.tick = self._tick_number()
            self._record(report)
        except Exception as exc:                    # noqa: BLE001 - named
            report.named.append({"record": getattr(exc, "code",
                                                   type(exc).__name__)})

    # -- the session-end pair ---------------------------------------------
    def ended_marker(self, sid):
        """The marker's own file: its path name, or the literal one an earlier
        close wrote for a capital id (found only by its exact name, r20)."""
        import owner_count
        folder = Path(self.state) / "ended"
        named = folder / ("%s.json" % owner_count.path_name(sid))
        literal = folder / ("%s.json" % sid)
        if os.path.normcase(str(named)) != os.path.normcase(str(literal)) \
                and not named.exists() \
                and owner_count.exact_child(folder, literal.name) is not None:
            return literal
        return named

    def _bootstrap(self, report):
        """SES-1: the handover list, taken over once, **before** the dispatch.

        The file is the caller's (`state/bootstrap.json`); this method only gives
        it the tick's one boundary, so a fault is named in the record and the
        rest of the tick goes on.
        """
        import dispatch
        import session_bootstrap
        ok, answer = dispatch._guarded("bootstrap", session_bootstrap.stage,
                                       self, report, at=report.at)
        if not ok:
            report.named.append(answer.as_dict())
            return {"state": "named", "code": answer.code,
                    "detail": answer.detail}
        return answer

    def _sessions(self, report):
        """The session-end pair, one marker at a time (W9).

        The evidence is moved **whole** — `os.replace` on the same volume — and
        only after the close, the capture and the ask have their records. A
        marker that cannot be opened (a sharing violation) is left where it is
        and named: the next tick reads it again. A marker that opens but is not
        a marker is moved aside whole, and that condition is paged once.
        """
        import dispatch
        import owner_count
        done = []
        folder = Path(self.state) / "ended"
        if not folder.is_dir():
            return done
        for marker in sorted(folder.glob("*.json")):
            if not marker.is_file():
                continue
            try:
                raw = marker.read_text(encoding="utf-8")
            except OSError as exc:
                # a marker that names a session is evidence that it ended,
                # readable or not (Z1): no new session for that lane, the dead
                # session's slot and lease at once, the marker named, one page
                # after five ticks. A lock is a moment, not a resurrection.
                self._hold_marker(marker.stem, report, exc)
                continue
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if not isinstance(body, dict) or any(
                    not isinstance(body.get(key), str) or not body.get(key)
                    for key in MARKER_KEYS):
                moved = self._aside_marker(marker, report)
                if moved is not None:
                    self._page_marker(marker.stem, report)
                continue
            try:
                # STO-4 r18: the id becomes a path (the marker's own name, the
                # custody folder); a marker whose id is not one path component
                # is set aside, named, and paged -- never used.
                try:
                    owner_count.session_component(body["sid"], "end_session")
                except owner_count.CountRefused as exc:
                    moved = self._aside_marker(marker, report)
                    done.append({"sid": body["sid"], "state": "refused",
                                 "code": exc.code,
                                 "detail": str(exc)[:400]})
                    self._page_session_refused(body["sid"], exc, report)
                    continue
                closed = self.end_session(body["sid"], body["log"],
                                          body["trace"], at=report.at)
                done.append(closed)
                if closed.get("state") in ("closed", "already_closed"):
                    import dispatch
                    dispatch.note_close_ask(self, closed.get("sid"),
                                            at=report.at)
                    self._release_marker(body["sid"], report)
                    self._aside_marker(marker, report)
            except Exception as exc:               # noqa: BLE001 - one session
                # STO-4 r18: one session that cannot be closed is that session's
                # row, not the end of the tick: the asks, the closing stage, the
                # backup, the board and the beats still run, and the condition
                # is paged once per session and code
                done.append({"sid": body.get("sid"), "state": "failed",
                             "code": getattr(exc, "code", type(exc).__name__),
                             "detail": str(exc)[:400]})
                self._page_session_refused(body.get("sid"), exc, report)
        return done

    def _page_session_refused(self, sid, exc, report):
        """One page per session and refusal code (STO-4 r18).

        The condition is kept while the refusal repeats and is cleared by the
        first tick the close is not refused, the way every other condition is
        (`pages.clear_conditions`).
        """
        import dispatch
        code = getattr(exc, "code", None) or type(exc).__name__
        dispatch.page_condition(
            self, report, "session_close_refused",
            [("session", str(sid or "")), ("code", str(code))],
            "The session %r cannot be closed here (%s): its copy is not taken "
            "and the close is retried on the next tick. The rest of the tick "
            "goes on." % (str(sid or "")[:80], code), report.at)

    # -- a marker held open by another program (Z1) -----------------------
    def _marker_events(self, sid=None):
        """Every marker record, oldest first; one sid's when it is named."""
        sql = ("SELECT seq, payload FROM events WHERE entity_type='marker'")
        args = ()
        if sid is not None:
            sql += " AND entity_id=?"
            args = (sid,)
        out = []
        for row in self._store().connection().execute(sql + " ORDER BY seq",
                                                      args):
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(dict(body, seq=row["seq"]))
        return out

    def _hold_marker(self, sid, report, exc):
        """A marker that cannot be read: the lane is ended all the same.

        One record, not one per tick: the row is written while the marker is
        fresh (its first sighting and its ticks up to the page), and after the
        page nothing more goes into the ledger until the marker can be read —
        a marker held for hours does not grow the log for hours.
        """
        conn = self._store().connection()
        seen = [one for one in self._marker_events(sid)
                if one.get("state") == "held"]
        count = len(seen) + 1
        if count > MARKER_PAGE_AFTER:
            # nothing new to say: the lane is ended, the meter and the view
            # already know it, and the page went out at the fifth tick
            self._free_session(sid)
            report.named.append({"marker": "%s.json" % sid,
                                 "code": ifc.LOCK_HELD,
                                 "detail": "the marker is still held open; the "
                                           "lane stays ended and starts "
                                           "nothing"})
            return None
        body = {"state": "held", "sid": sid, "ticks": count,
                "why": "%s: %s" % (type(exc).__name__, str(exc)[:160]),
                "at": report.at}
        revision = self._store().current_revision(conn, "marker", sid)
        try:
            self._store().append(conn, ifc.Event(
                event_id="marker:%s:held:%d" % (sid, count), kind="hold",
                entity_type="marker", entity_id=sid, at=report.at,
                payload=body), revision)
        except ifc.InterfaceRefused as refused:
            report.named.append({"marker": "%s.json" % sid,
                                 "code": refused.code,
                                 "detail": str(refused.detail)[:200]})
        # the dead session's slot and lease go at once
        released = self._free_session(sid)
        report.named.append({"marker": "%s.json" % sid, "code": ifc.LOCK_HELD,
                             "detail": "the marker is held open; the lane is "
                                       "ended and its slot and lease go: %r"
                                       % (released,)})
        if count >= MARKER_PAGE_AFTER:
            import dispatch
            dispatch.page_condition(
                self, report, "marker_held", [("marker", sid)],
                "An ended session's marker is held open by another program; "
                "the governor keeps waiting for it and starts no new session "
                "for that lane.", report.at)
        return body

    def _release_marker(self, sid, report):
        """The marker could be read: its record says so, once."""
        conn = self._store().connection()
        if not [one for one in self._marker_events(sid)
                if one.get("state") == "held"]:
            return None
        revision = self._store().current_revision(conn, "marker", sid)
        body = {"state": "read", "sid": sid, "at": report.at}
        try:
            self._store().append(conn, ifc.Event(
                event_id="marker:%s:read:%d" % (sid, revision + 1), kind="state",
                entity_type="marker", entity_id=sid, at=report.at,
                payload=body), revision)
        except ifc.InterfaceRefused:
            return None
        return body

    def _free_session(self, sid):
        """One session's held slot and its lease, freed together."""
        conn = self._store().connection()
        released = {"slot": None, "lease": None}
        for slot in self.leases().held_slots():
            if str(slot.session_id).casefold() != str(sid).casefold():
                continue
            try:
                self.leases().release_slot(slot.slot_id, slot.session_id)
                released["slot"] = slot.slot_id
            except ifc.InterfaceRefused as exc:
                released["slot"] = {"code": exc.code}
        row = conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                           (sid,)).fetchone()
        if row is not None and row["lease_id"]:
            lease = conn.execute("SELECT * FROM leases WHERE id=?",
                                 (row["lease_id"],)).fetchone()
            if lease is not None and lease["state"] == "held":
                try:
                    self.leases().release(lease["id"], lease["owner_id"],
                                          "the marker says the session ended")
                    released["lease"] = lease["id"]
                except ifc.InterfaceRefused as exc:
                    released["lease"] = {"code": exc.code}
        return released

    def _aside_marker(self, marker, report):
        """Move one marker whole, under its own name, and record that it went."""
        folder = Path(self.state) / "markers-aside"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / marker.name
        try:
            os.replace(str(marker), str(path))
        except OSError as exc:
            report.named.append({"marker": marker.name, "code": ifc.LOCK_HELD,
                                 "detail": "it cannot be moved aside: %s"
                                           % str(exc)[:160]})
            return None
        entry = {"path": str(path), "why": "a marker that is not a marker"}
        report.moved_aside.append(entry)
        return entry

    def _page_marker(self, name, report):
        """One page per unreadable marker, keyed by the marker's own name."""
        import dispatch
        return dispatch.page_condition(
            self, report, "marker_unreadable", [("marker", name)],
            "An ended session's marker cannot be read; it is kept aside and "
            "that session is not closed from it.", report.at)

    def end_session(self, sid, log_path, trace_path, at=None):
        """`capture(final=True)` before `close_session`, and one close only."""
        import owner_count
        import owner_input
        if not isinstance(sid, str) or not sid.strip():
            raise GovRefused("end_session", ifc.ARGUMENT_MISSING, "no session id")
        # STO-4 r18: the id becomes a path (custody folder, marker name); one
        # rule, in owner_count, before anything is written for it
        owner_count.session_component(sid, "end_session")
        for name, value in (("log_path", log_path), ("trace_path", trace_path)):
            if not isinstance(value, str) or not os.path.isabs(value):
                raise GovRefused("end_session", ifc.ARGUMENT_MISSING,
                                 "%s is not an absolute path" % name)
        stamp = clock.now(at or self.now())
        conn = self._store().connection()
        already = conn.execute(
            "SELECT 1 FROM events WHERE entity_type='session' AND entity_id=? "
            "AND id LIKE 'closed_copy:%'", (sid,)).fetchone()
        if already is not None:
            return {"sid": sid, "state": "already_closed", "at": stamp}
        lane = self._session_lane(conn, sid)
        scan = {}

        def screen(path):
            scan.clear()
            scan.update(self._screen_copy(path, sid, lane, log_path, at=stamp))
            return scan

        # R9: the copy is made first; the count's rows are built from its bytes
        copy = owner_count.copy_to_custody(conn, sid, log_path, self.custody,
                                           at=stamp, screen=screen)
        trace = state_schema.open_trace(trace_path)
        try:
            import dispatch
            prompts = dispatch.note_prompts_into(trace, conn, sid)
            rebuilt = owner_input.capture(trace, sid, copy["path"], at=stamp,
                                          final=True, fresh=True,
                                          proven=prompts["prompts"])
        finally:
            trace.close()
        trace = state_schema.open_trace(trace_path)
        try:
            closed = owner_count.close_session(conn, trace, sid, log_path,
                                               self.custody, at=stamp,
                                               screen=screen, copy=copy)
        finally:
            trace.close()
        # the close names the run this session carried, so a lane made again
        # after a loss closes on its own attempt (X7)
        run = conn.execute("SELECT id FROM runs WHERE session_id=? ORDER BY "
                           "rowid DESC LIMIT 1", (sid,)).fetchone()
        body = {"sid": sid, "at": stamp, "log": log_path, "trace": trace_path,
                "run_id": None if run is None else run["id"],
                "comparison": closed.get("comparison", {}),
                "copy": closed.get("copy", {}),
                "discarded": rebuilt.get("discarded") or [],
                "prompts": {key: prompts.get(key) or []
                            for key in ("written", "overwritten", "foreign",
                                        "skipped", "unhashed")}}
        revision = self._store().current_revision(conn, "session", sid)
        self._store().append(conn, ifc.Event(
            event_id="session_end:%s:%s" % (sid, stamp), kind="state",
            entity_type="session", entity_id=sid, at=stamp,
            payload={key: body[key] for key in
                     ("at", "log", "trace", "comparison", "copy", "run_id",
                      "prompts", "discarded")}),
            revision)
        # the row is the pair's own mirror: the frozen schema gives a session no
        # state transition (R-S2-2), so the close is written where the row is,
        # after the ledger holds the record of it — that is what the lane view
        # reads as ENDED and what W5 refuses to wake.
        conn.execute("UPDATE sessions SET state='closed' WHERE sid=?", (sid,))
        conn.commit()
        # STO-4: the one entry point STO-4 names has run on the bytes before
        # they were placed; the close says whether the copy was kept or withheld
        return dict(body, state="closed",
                    scan=scan or {"state": "not_scanned",
                                  "code": ifc.ADAPTER_UNKNOWN,
                                  "detail": "the close took no copy to scan"})

    def _session_lane(self, conn, sid):
        row = conn.execute("SELECT lane FROM sessions WHERE sid=?",
                           (sid,)).fetchone()
        lane = row["lane"] if row is not None else None
        return lane if isinstance(lane, str) and lane.strip() else None

    def _screen_copy(self, path, sid, lane, log_path, at=None):
        """STO-4: scan the staged bytes of a closing session; a hit blocks its lane.

        `path` is the staging file `copy_to_custody` wrote inside this project's
        staging folder; `log_path` is the host's own log, and it is the **target
        the incident names** — a staging file is removed the moment the scan is
        done, and an incident that named it would block nothing.
        `incidents.scan_transcript` opens the incident for the lane the session
        belonged to, and `outbound_gate.lane_refusal` (which `dispatch` asks
        before a start and before a wake) then refuses that lane. The incident's
        own page is the tick's incident step, one per open incident.

        A session with **no lane** is scanned all the same: a clean copy goes
        into custody as any other, and a hit is opened on `NO_LANE`, a name no
        lane answers to, so the incident is visible (the incident page lists
        every open one) and the copy is withheld. A copy that cannot be scanned
        opens the incident too: custody of something that could not be scanned is
        not allowed either way.
        """
        import incidents
        folder = os.path.dirname(os.path.abspath(self.db))
        who = lane or NO_LANE
        try:
            incident = incidents.scan_transcript(
                folder, path, who, session=sid, policy=self.page_policy,
                at=at, target=str(log_path))
        except Exception as exc:               # noqa: BLE001 - a named refusal
            code = getattr(exc, "code", None) or "scan_refused"
            detail = "%s: %s" % (type(exc).__name__, str(exc)[:400])
            try:
                opened = incidents.open_incident(
                    folder, who, str(log_path), ("scan_refused",),
                    session=sid, at=at)
                incident_id = opened.get("id")
            except Exception as again:         # noqa: BLE001 - the store's own
                return {"state": "refused", "code": code, "detail": detail,
                        "incident": None,
                        "store": getattr(again, "code", type(again).__name__)}
            return {"state": "refused", "code": code, "detail": detail,
                    "incident": incident_id}
        if incident is None:
            return {"state": "clean"}
        return {"state": "incident",
                "incident": incident.get("id"),
                "rules": list(incident.get("rules") or ())}

    # -- the loop ----------------------------------------------------------
    def run(self, once=False, sleep=None):
        sleep = sleep or time.sleep
        while True:
            report = self.run_tick()
            if once:
                return report
            sleep(TICK_SECONDS)


def reading_now(state_root, leases=None, host=None, policy=None,
                settle_seconds=None, now=None):
    """The cap reading the tick takes itself: disk, RAM, the classes, the host.

    What the host can answer is measured: a session whose activity is `busy` is
    one request in flight. N1: only a busy session whose slot is **older than
    the meter's settle window** (`settle_seconds`, the meter's own number) is
    counted in `provider_in_flight`; a younger one is already counted by the
    meter's `used`, and counting it here too would take its place away twice.
    The younger ones are named in `provider_source`. What nothing can answer is
    named as unmeasured there — the token count is not readable from here
    (GOV-5's preflight owns it), so it is counted as zero **and said so**,
    rather than stopping every dispatch on a term no lane can feed yet.
    """
    usage = shutil.disk_usage(state_root)
    busy, seen, unreadable, young = 0, 0, 0, 0
    stamp = clock.now(now)
    rows = []
    if leases is not None:
        try:
            rows = leases.held_slots()
        except Exception:                  # noqa: BLE001 - unreadable holds
            rows = []
    if host is not None:
        for slot in rows:
            seen += 1
            view = _activity_of(host, slot.session_id)
            if view is None:
                # K3: an unreadable slot is BUSY (it may be running), and the
                # source says how many of the slots could not be read
                busy += 1
                unreadable += 1
                continue
            state = str(view.get("state") or "").strip().lower()
            running = state not in ("idle", "completed", "interrupted", "")
            if state == "idle" and view.get("ended") is None:
                # K4: its turn is not shown yet; N3: that lasts only while the
                # slot is younger than the window — past it, an idle session
                # with no turn is idle (a session never prompted is not busy)
                if settle_seconds and \
                        not _slot_is_young(slot, stamp, settle_seconds):
                    continue
                running = True
            if not running:
                continue
            if settle_seconds and settle_seconds > 0 and \
                    _slot_is_young(slot, stamp, settle_seconds):
                young += 1
                continue
            busy += 1
    source = "tick: %d busy of %d slots; tokens unmeasured (counted 0, " \
             "GOV-5 owns them)" % (busy, seen)
    if unreadable:
        source += "; %d slot(s) unreadable, counted busy (K3)" % unreadable
    if young:
        source += "; %d young slot(s) counted by the meter" % young
    row = {"free_bytes": int(usage.free), "ram_bytes": _free_ram(),
           "wt_bytes": _folder_bytes(_root("wt")),
           "cache_bytes": _folder_bytes(_root("cache")),
           "session_bytes": _folder_bytes(_root("sessions")),
           "provider_in_flight": busy, "provider_input_tokens": 0,
           "provider_credit": None,
           "provider_source": source}
    return row


def _slot_is_young(slot, now, window_seconds):
    """Is this held slot newer than the meter's settle window at `now`?

    The rule lives in `caps.slot_is_young`; this is the reading's door to it.
    """
    import caps
    return caps.slot_is_young(slot, now, window_seconds)


def _activity_of(host, session_id):
    """One session's activity and whether a turn of it ended, through the adapter.

    `SessionHost` answers both in its `session()` record (the activity word and
    `last_turn_outcome`); an adapter with a bare `activity()` call answers the
    word alone. A call that raises is None — unreadable, which is BUSY (K3), not
    idle: the slot may be running.
    """
    try:
        if hasattr(host, "activity"):
            activity = host.activity(session_id)
            state = getattr(activity, "activity", None)
            if state is None and isinstance(activity, dict):
                state = activity.get("state")
            return {"state": state, "ended": "unknown"}
        if hasattr(host, "session"):
            record = host.session(session_id)
            state = getattr(record, "activity", None)
            ended = getattr(record, "last_turn_outcome", None)
            if state:
                return {"state": state, "ended": ended}
            busy = getattr(record, "busy", None)
            if busy is False:
                return {"state": "idle", "ended": ended}
            return {"state": "busy", "ended": ended}
    except Exception:                  # noqa: BLE001 - an unreadable slot is busy
        return None
    return None


def _holder_line(holders):
    """Who holds the log, where this process can say: a pid, or that nobody can.

    M4: the seconds are how long the reader has been open, not the bound it was
    given.
    """
    names = [one for one in (holders or ()) if one.get("pid")]
    if not names:
        return (" The holder is outside this process: Windows names no process "
                "holding a file, so it cannot be named here.")
    now = time.time()
    return " The holder is " + ", ".join(
        "pid %s (%s, open %.1fs)" % (
            one["pid"], one.get("what") or "a read",
            max(0.0, now - float(one.get("opened_at") or now)))
        for one in names) + "."


def _root(name):
    try:
        import paths
        return str(paths.get(name))
    except Exception:                # noqa: BLE001 - an unreadable root is None
        return None


def _folder_bytes(path, cap=20000):
    if not path or not os.path.isdir(path):
        return 0
    total, seen = 0, 0
    for base, dirs, files in os.walk(path):
        for name in files:
            seen += 1
            if seen > cap:
                return total
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                continue
    return total


def _free_ram():
    """Free physical memory in bytes, or None where it cannot be read."""
    if os.name != "nt":
        return None

    class _Memory(ctypes.Structure):
        """MEMORYSTATUSEX: two DWORDs and seven DWORDLONGs, 64 bytes in all."""
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                    ("total_page", ctypes.c_ulonglong),
                    ("free_page", ctypes.c_ulonglong),
                    ("total_virtual", ctypes.c_ulonglong),
                    ("free_virtual", ctypes.c_ulonglong),
                    ("available_extended", ctypes.c_ulonglong)]

    status = _Memory()
    status.length = ctypes.sizeof(_Memory)
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        call = kernel.GlobalMemoryStatusEx
        call.argtypes = [ctypes.POINTER(_Memory)]
        call.restype = ctypes.c_int
        if not call(ctypes.byref(status)):
            return None
    except (OSError, AttributeError):
        return None
    value = int(status.free)
    return value if value > 0 else None


def main(argv=None):                       # pragma: no cover - the shipped CLI
    parser = argparse.ArgumentParser(
        prog="gov.tick",
        description="the governor: spool, snapshot, release, dispatch")
    parser.add_argument("--config", required=True,
                        help="the governor's configuration (JSON, absolute paths)")
    parser.add_argument("--once", action="store_true",
                        help="one tick, then exit (the scheduled task's shape)")
    parser.add_argument("--interval", type=float, default=TICK_SECONDS)
    args = parser.parse_args(argv)
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"state": "refused", "code": ifc.ARGUMENT_MISSING,
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return EXIT_REFUSED
    # STO-1[4]: a release's tick is started by its definition, which names the
    # bytecode prefix; a hand start of a release is refused by name, and a
    # development tree says so in the report instead of passing silently.
    import py_start
    start_state, start_code, start_why = py_start.check(
        (config or {}).get("manifest") if isinstance(config, dict) else None)
    if start_state in ("refused", "unstarted"):
        print(json.dumps({"state": "refused", "call": "environment",
                          "code": start_code, "detail": start_why},
                         sort_keys=True))
        return EXIT_REFUSED
    try:
        governor = Governor(config, config_path=args.config)
    except GovRefused as exc:
        print(json.dumps({"state": "refused", "call": exc.call,
                          "code": exc.code, "detail": exc.detail},
                         sort_keys=True))
        return EXIT_REFUSED
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:                   # noqa: BLE001 - JSON, no traceback
        print(json.dumps({"state": "refused", "call": "start",
                          "code": getattr(exc, "code", None)
                                  or ifc.ADAPTER_UNKNOWN,
                          "detail": "%s: %s" % (type(exc).__name__,
                                                str(exc)[:1200])}, sort_keys=True))
        return EXIT_REFUSED
    try:
        while True:
            try:
                report = governor.run_tick()
            except GovRefused as exc:
                print(json.dumps({"state": "refused", "code": exc.code,
                                  "detail": exc.detail,
                                  "report": (exc.report.as_dict()
                                             if exc.report is not None else None)},
                                 sort_keys=True))
                return EXIT_REFUSED
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:           # noqa: BLE001 - JSON, never a trace
                print(json.dumps({"state": "refused",
                                  "code": getattr(exc, "code", None)
                                          or ifc.ADAPTER_UNKNOWN,
                                  "detail": "%s: %s" % (type(exc).__name__,
                                                        str(exc)[:1200])},
                                 sort_keys=True))
                return EXIT_REFUSED
            print(json.dumps(report.as_dict(), sort_keys=True))
            if args.once:
                governor.wait_train()
                return EXIT_OK
            time.sleep(args.interval)
    finally:
        governor.close()


if __name__ == "__main__":
    sys.exit(main())
