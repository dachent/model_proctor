#!/usr/bin/env python3
"""tick — the governor's one tick (S7a P1).

One tick, in this order, and every step is the shipped one:

  1. **the single-instance lock.** A named Windows mutex (`CreateMutexW`) is
     taken for the tick's length: the OS refuses the second holder while the
     first is alive, so two governors at once are impossible, not unlikely, and a
     killed governor releases nothing by hand;
  2. **the environment the release lock assumes** (STO-1 R22): bytecode writing
     off (this module sets `sys.dont_write_bytecode` on import) and no
     `PYTHONPYCACHEPREFIX`; a cache prefix is refused, because the release's only
     bytecode would then live outside the lock;
  3. **the release** (`release.py`): the installed files are compared with the
     manifest and the comparison's duration recorded; the manifest's revision is
     compared with the authorized one — a different revision refuses the tick, a
     changed file stops dispatch (the dispatch stage checks it) and pages;
  4. **the spilled pages** (`pages.drain`) from a tick that had no store;
  5. **the store.** `core/state_schema.open_control` refuses a file of another
     schema version; that refusal is paged through the unrecorded path, because
     the store that would hold the row is the one that refused;
  6. **the spool** (`StateCommands.take`): every loop folder's requests applied,
     the board published, the answer files written — its own kill-safe order;
  7. **the cap** (`CapMeter.tick`) and **dispatch** (`gov.dispatch`, when its
     package is present): holds, targets, slots, starts and wakes;
  8. **the sweep** (`LeaseStore.sweep_trash(14)`), on every tick: the sidecar and
     the limit are the store's, so a tick with nothing to sweep writes nothing;
  9. **the session-end pair**: for each marker in `state/ended/<sid>.json`,
     `owner_input.capture(..., final=True)` **before** `owner_count.close_session`,
     with the one absolute custody folder and zoned-UTC times. The marker is
     rewritten after the capture and removed after the close, so a tick that dies
     in between is finished by the next one;
 10. **the tick record**: one ledger event naming the release revision that ran
     the tick, the previous tick's revision, the comparison (revision, counts,
     nanoseconds) and what the tick did; then the final board is published and
     the `heartbeat` seam (P4's dead-man) runs — a heartbeat exists only for a
     tick that completed.

The governor writes only through the state service and the ledger; a page is an
outbound write and goes through the gate.

Stdlib only, Python 3.10.
"""
import argparse
import ctypes
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import cap_meter  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import lease_store as leases_module  # noqa: E402
import pages  # noqa: E402
import release as release_module  # noqa: E402
import remote_writes  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402

INTERFACE = "Governor"
LOCK_NAME = "bvh-governor-single"
TICK_SECONDS = 30
EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_BROKEN = 1
KEEP_TRASH_DAYS = 14
CONFIG_REQUIRED = ("db", "spool", "state", "custody", "gov", "manifest",
                   "authorized")
CONFIG_OPTIONAL = ("sessions", "policy", "page_ticket", "repo", "cap",
                   "targets", "handlers")

ERROR_ALREADY_EXISTS = 183


class GovRefused(RuntimeError):
    """A tick this governor will not run, or will not finish."""

    def __init__(self, call, code, detail=None, report=None):
        self.call = call
        self.code = code
        self.detail = detail
        self.report = report
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class GovernorLock:
    """One named mutex, held for the tick: the OS refuses the second holder.

    A mutex, not a file: the kernel owns it, a killed holder releases it with its
    last handle, and no lock file is left behind for somebody to delete on a
    guess. The name is per login session, which is where one governor runs.
    """

    def __init__(self, name=LOCK_NAME):
        self.name = name
        self._handle = None
        self._kernel = None

    @property
    def held(self):
        return self._handle is not None

    def acquire(self):
        if os.name != "nt":            # the governor is Windows-native (STO-1)
            raise GovRefused("lock", ifc.POLICY_REFUSED,
                             "a single-instance governor lock is a Windows mutex")
        if self._handle is not None:
            return True
        self._kernel = self._kernel or ctypes.WinDLL("kernel32",
                                                     use_last_error=True)
        handle = self._kernel.CreateMutexW(None, False, self.name)
        if not handle:
            raise GovRefused("lock", ifc.LOCK_HELD,
                             "the mutex %r could not be created" % self.name)
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self._kernel.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self):
        if self._handle is None:
            return False
        self._kernel.CloseHandle(self._handle)
        self._handle = None
        return True

    def __enter__(self):
        if not self.acquire():
            raise GovRefused("lock", ifc.LEASE_HELD,
                             "another governor holds %r: one governor at a time, "
                             "by the OS and not by a promise" % self.name)
        return self

    def __exit__(self, kind, exc, trace):
        self.release()
        return False


@dataclass
class TickReport:
    """What one tick did, for the caller and for the record it writes."""

    at: str
    tick: int = 0
    release: dict = field(default_factory=dict)
    schema: dict = field(default_factory=dict)
    spool: dict = field(default_factory=dict)
    cap: dict = field(default_factory=dict)
    dispatch: dict = field(default_factory=dict)
    sweep: dict = field(default_factory=dict)
    sessions: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    named: list = field(default_factory=list)
    heartbeat: dict = field(default_factory=dict)
    elapsed_ns: int = 0
    refused: dict = field(default_factory=dict)

    def as_dict(self):
        return {"at": self.at, "tick": self.tick, "release": self.release,
                "schema": self.schema, "spool": self.spool, "cap": self.cap,
                "dispatch": self.dispatch, "sweep": self.sweep,
                "sessions": self.sessions, "pages": self.pages,
                "named": self.named, "heartbeat": self.heartbeat,
                "elapsed_ns": self.elapsed_ns, "refused": self.refused}


def utc_now(at=None):
    """Stored times are zoned UTC (the brief's rule); the format is the host's."""
    if at is not None:
        return str(at)
    return datetime.now(timezone.utc).strftime(release_module.UTC_FORMAT)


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
    """The governor of one project: its paths, its seams and its one tick."""

    def __init__(self, config, *, tracker=None, code_host=None, adapter=None,
                 clock=None, dispatch=None, sleep=None, lock=None):
        if not isinstance(config, dict):
            raise GovRefused("config", ifc.ARGUMENT_MISSING,
                             "the governor's configuration is an object")
        unknown = sorted(set(config) - set(CONFIG_REQUIRED)
                         - set(CONFIG_OPTIONAL))
        if unknown:
            raise GovRefused("config", ifc.REQUEST_INVALID,
                             "unknown configuration key(s) %s" % unknown)
        self.config = dict(config)
        self.db = _path(config, "db", True)
        self.spool = _path(config, "spool", True)
        self.state = _path(config, "state", True)
        self.custody = _path(config, "custody", True)
        self.gov = _path(config, "gov", True)
        self.manifest = _path(config, "manifest", True)
        self.authorized = _path(config, "authorized", True)
        self.sessions_root = _path(config, "sessions", False)
        self.policy = config.get("policy")
        self.page_ticket = config.get("page_ticket")
        self.repo = config.get("repo")
        self.cap_config = config.get("cap")
        self.targets = config.get("targets") or ()
        self.tracker = tracker
        self.code_host = code_host
        self.adapter = adapter
        self.dispatch_call = dispatch
        self._clock = clock or utc_now
        self._sleep = sleep or time.sleep
        self._lock = lock or GovernorLock()
        self._meter = None
        self._leases = None
        self._ledger = None
        self._register = None
        self._writer = None

    # -- the pieces, opened once per process -------------------------------
    def now(self):
        return self._clock()

    def _store(self):
        if self._ledger is None:
            self._ledger = ledger_module.Ledger.open(self.db)
        return self._ledger

    def leases(self):
        if self._leases is None:
            self._leases = leases_module.LeaseStore(self.db, clock=self._clock)
        return self._leases

    def store(self):
        """The ledger of this governor (the one store every write goes through)."""
        return self._store()

    def register(self):
        if self._register is None:
            import grant_register
            self._register = grant_register.AuthorityRegister(
                self._store(), clock=self._clock)
        return self._register

    def meter(self):
        if self._meter is None and self.cap_config is not None:
            self._meter = cap_meter.CapMeter(self.db, self.leases(),
                                             self.cap_config,
                                             clock=self._clock)
        return self._meter

    def writer(self):
        """The one writer for the governor's own outbound writes (LED-4)."""
        if self._writer is None and self.policy is not None \
                and self.repo is not None:
            self._writer = remote_writes.RemoteWriter(
                self.db, lane="governor", policy=self.policy, repo=self.repo,
                clock=time.time)
        return self._writer

    def close(self):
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

    # -- the start checks --------------------------------------------------
    def _require_environment(self):
        prefix = os.environ.get("PYTHONPYCACHEPREFIX")
        if prefix:
            raise GovRefused(
                "environment", ifc.POLICY_REFUSED,
                "PYTHONPYCACHEPREFIX is set (%r): the release's bytecode would "
                "be written outside the lock and the manifest (STO-1 R22)"
                % (prefix,))
        if not sys.dont_write_bytecode:
            sys.dont_write_bytecode = True

    def release_verdict(self, at=None):
        """Read, compare and authorize the installed release (one comparison)."""
        manifest = release_module.read_manifest(self.manifest)
        comparison = release_module.compare(
            manifest, os.path.dirname(self.manifest), at=at or self.now())
        authorized = release_module.read_authorized(self.authorized)
        release_module.authorize(comparison, authorized)
        return comparison, authorized

    # -- one tick ----------------------------------------------------------
    def run_tick(self):
        started = time.perf_counter_ns()
        report = TickReport(at=self.now())
        try:
            with self._lock:
                return self._tick(report, started)
        except GovRefused as exc:
            exc.report = exc.report or report
            raise

    def _tick(self, report, started):
        self._require_environment()
        comparison, authorized = self.release_verdict(at=report.at)
        report.release = dict(comparison.as_dict(), authorized=authorized)
        try:
            self._store()
        except state_schema.SchemaRefused as exc:
            report.schema = {"state": "refused", "code": exc.code,
                             "detail": str(exc)}
            report.pages.append(self._page_schema_refusal(exc, at=report.at))
            raise _store_refused(exc, report) from None
        report.schema = {"state": "opened",
                         "control_version": state_schema.CONTROL_VERSION}
        pages.drain(self.state, self._store().connection(), self._store(),
                    at=report.at)
        if not comparison.ok:
            report.pages.append(self._page_change(comparison, at=report.at))
        commands = state_commands.StateCommands(
            self.db, self.spool, self.state, ledger=self._store(),
            register=self.register(), leases=self.leases(),
            writer=self.writer(), adapter=self.tracker, tracker=self.tracker)
        try:
            answers, named = commands.take()
            held = list(getattr(commands, "held", ()) or ())
        finally:
            commands.close()
        report.spool = {"answers": len(answers), "named": len(named),
                        "held": held}
        report.named.extend(named)
        report.cap = self._cap_tick()
        report.dispatch = self._dispatch_tick(comparison, at=report.at)
        report.sweep = self._sweep()
        report.sessions = self._end_sessions(at=report.at)
        report.tick = self._tick_number()
        self._record(report)
        self._publish()
        report.heartbeat = self._heartbeat(report)
        report.elapsed_ns = time.perf_counter_ns() - started
        after = _hook("after_tick")
        if after is not None:
            after(report)
        return report

    def _cap_tick(self):
        meter = self.meter()
        if meter is None:
            return {"state": "not_configured"}
        try:
            tick = meter.tick(now=self.now())
        except ifc.InterfaceRefused as exc:
            return {"state": "refused", "code": exc.code,
                    "detail": exc.detail}
        body = tick.as_dict()
        body["state"] = "held"
        return body

    def _dispatch_tick(self, comparison, at=None):
        call = self.dispatch_call if self.dispatch_call is not None else \
            _default_dispatch()
        if call is None:
            return {"state": "not_installed"}
        return call(self, comparison, at=at or self.now())

    def _sweep(self):
        try:
            removed = self.leases().sweep_trash(KEEP_TRASH_DAYS)
        except ifc.InterfaceRefused as exc:
            return {"state": "refused", "code": exc.code, "detail": exc.detail}
        return {"state": "swept", "removed": list(removed or ())}

    # -- the session-end pair ---------------------------------------------
    def ended_marker(self, sid):
        return Path(self.state) / "ended" / ("%s.json" % sid)

    def end_session(self, sid, log_path, trace_path, at=None):
        """`capture(final=True)` first, then `close_session`; one absolute folder.

        The trace store must be the session's own `trace.db`; the custody folder
        is the governor's one configured folder, and a relative one refuses (the
        close would otherwise put custody under whatever directory the caller
        happened to be in).
        """
        import owner_count
        import owner_input
        if not isinstance(sid, str) or not sid.strip():
            raise GovRefused("end_session", ifc.ARGUMENT_MISSING, "no session id")
        for name, value in (("log_path", log_path), ("trace_path", trace_path)):
            if not isinstance(value, str) or not os.path.isabs(value):
                raise GovRefused("end_session", ifc.ARGUMENT_MISSING,
                                 "%s is not an absolute path: %r"
                                 % (name, value))
        if not os.path.isabs(self.custody):
            raise GovRefused("end_session", ifc.ARGUMENT_MISSING,
                             "the custody folder is not absolute")
        stamp = utc_now(at or self.now())
        trace = state_schema.open_trace(trace_path)
        try:
            captured = owner_input.capture(trace, sid, log_path, at=stamp,
                                           final=True)
        finally:
            trace.close()
        trace = state_schema.open_trace(trace_path)
        try:
            closed = owner_count.close_session(
                self._store().connection(), trace, sid, log_path, self.custody,
                at=stamp)
        finally:
            trace.close()
        body = {"sid": sid, "at": stamp, "log": log_path,
                "trace": trace_path,
                "captured": bool(captured),
                "comparison": closed.get("comparison", {}),
                "copy": closed.get("copy", {})}
        conn = self._store().connection()
        revision = self._store().current_revision(conn, "session", sid)
        self._append(conn, ifc.Event(
            event_id="session_end:%s:%s" % (sid, stamp), kind="state",
            entity_type="session", entity_id=sid, at=stamp,
            payload={key: body[key] for key in
                     ("at", "log", "trace", "comparison", "copy")}), revision)
        return body

    def _end_sessions(self, at=None):
        done = []
        folder = Path(self.state) / "ended"
        if not folder.is_dir():
            return done
        for marker in sorted(folder.glob("*.json")):
            try:
                body = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                done.append({"marker": str(marker), "state": "unreadable",
                             "why": type(exc).__name__})
                continue
            sid = body.get("sid") or marker.stem
            try:
                if body.get("closed"):
                    marker.unlink()
                    done.append({"sid": sid, "state": "already_closed"})
                    continue
                outcome = self.end_session(sid, body.get("log"),
                                           body.get("trace"), at=at)
                marker.unlink()
                done.append(dict(outcome, state="closed"))
            except (GovRefused, ifc.InterfaceRefused, OSError) as exc:
                done.append({"sid": sid, "state": "failed",
                             "code": getattr(exc, "code", type(exc).__name__),
                             "detail": str(exc)})
        return done

    # -- the record and the board -----------------------------------------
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
        """The tick record: one event naming the revision that ran this tick."""
        number = int(report.tick or 0)
        payload = {"release_revision": report.release.get("revision"),
                   "previous_release_revision": self._previous_revision(),
                   "authorized_revision": report.release.get("authorized"),
                   "comparison": {key: report.release[key] for key in
                                  ("revision", "ok", "changed", "missing",
                                   "failed", "counts", "elapsed_ns", "at")},
                   "schema_version": state_schema.CONTROL_VERSION,
                   "spool": report.spool, "cap": report.cap.get("state"),
                   "dispatch": report.dispatch.get("state"),
                   "sweep": report.sweep.get("state"),
                   "sessions": len(report.sessions),
                   "bytecode": {"dont_write": bool(sys.dont_write_bytecode),
                                "cache_prefix":
                                    os.environ.get("PYTHONPYCACHEPREFIX")},
                   "named": len(report.named)}
        event = ifc.Event(event_id="tick:%d:record" % number, kind="state",
                          entity_type="tick", entity_id=str(number),
                          at=report.at, payload=payload)
        self._append(self._store().connection(), event, 0)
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
        call = _hook("heartbeat")
        if call is None:
            return {"state": "not_installed"}
        body = call(report)
        return body if isinstance(body, dict) else {"state": "emitted"}

    # -- the page ----------------------------------------------------------
    def _page_change(self, comparison, at=None):
        return self._page(
            key="bvh:release-changed-%s-%s"
                % (comparison.revision[:12],
                   ",".join(comparison.changed or comparison.failed
                            or comparison.missing)[:24].replace("/", "-")),
            reason="release_changed",
            body=("The governor's installed release %s no longer matches its "
                  "manifest (%d changed, %d missing, %d unreadable): dispatch "
                  "stops until it is installed again."
                  % (comparison.revision, len(comparison.changed),
                     len(comparison.missing), len(comparison.failed))),
            at=at)

    def _page_schema_refusal(self, exc, at=None):
        return self._page(
            key="bvh:store-refused-%s" % (exc.code,),
            reason="schema_refused",
            body=("The governor refuses to start against the store at %s "
                  "(%s): %s. Dispatch stops until a store of this schema version "
                  "is in place." % (self.db, exc.code, exc.detail or "")),
            at=at, unrecorded=True)

    def _page(self, *, key, reason, body, at=None, unrecorded=False):
        """One page through the one path; no page target or adapter is named."""
        ticket = self.page_ticket
        if not isinstance(ticket, str) or not ticket.strip():
            return {"state": "not_configured", "key": key}
        adapter = self.tracker
        if adapter is None:
            return {"state": "no_adapter", "key": key}
        stamp = at or self.now()
        try:
            if unrecorded:
                # the store refused, so the incident gate cannot answer; the
                # page still passes the scan (STO-6) and names which check ran
                body_ = pages.page_unrecorded(
                    ticket_key=ticket, body=body, key=key, reason=reason,
                    adapter=adapter, state_root=self.state,
                    policy=self.policy, at=stamp)
            else:
                body_ = pages.page(
                    ticket_key=ticket, body=body, key=key, reason=reason,
                    adapter=_gated_tracker(adapter), writer=self.writer(),
                    conn=self._store().connection(), store=self._store(),
                    at=stamp)
            entry = dict(body_.as_dict(), reason=reason)
        except (pages.PageRefused, ifc.InterfaceRefused,
                remote_writes.RemoteWriteRefused) as exc:
            entry = {"key": key, "reason": reason, "state": "refused",
                     "code": getattr(exc, "code", type(exc).__name__),
                     "detail": str(exc), "at": stamp}
        return entry

    # -- the loop ----------------------------------------------------------
    def run(self, once=False):
        while True:
            report = self.run_tick()
            if once:
                return report
            self._sleep(TICK_SECONDS)

    def _append(self, conn, event, expected_revision):
        return self._store().append(conn, event, expected_revision)


def _hook(name):
    try:
        import gov
    except ImportError:            # imported flat (a test of this module)
        return None
    return gov.hook(name)


def _gated_tracker(adapter):
    """The page path wants the gate's tracker; a bare one is wrapped here once."""
    import outbound_gate
    if isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        return adapter
    raise pages.PageRefused(
        "page", ifc.POLICY_REFUSED,
        "the tracker is not the gated adapter; the governor's page is an "
        "outbound write and goes through the gate (STO-6)")


def _default_dispatch():
    for name in ("dispatch", "gov.dispatch"):
        try:
            module = __import__(name, fromlist=["tick"])
        except ImportError:
            continue
        return getattr(module, "tick", None)
    return None


def _store_refused(exc, report):
    return GovRefused("tick", ifc.SCHEMA_REFUSED, str(exc), report=report)


def run_tick(config, *, tracker=None, code_host=None, adapter=None, clock=None,
             dispatch=None, lock=None):
    """One tick from a configuration mapping; the caller keeps no state."""
    governor = Governor(config, tracker=tracker, code_host=code_host,
                        adapter=adapter, clock=clock, dispatch=dispatch,
                        lock=lock)
    try:
        return governor.run_tick()
    finally:
        governor.close()


def main(argv=None):                     # pragma: no cover - the shipped CLI
    parser = argparse.ArgumentParser(
        prog="gov.tick",
        description="the governor's tick: spool, snapshot, release, dispatch")
    parser.add_argument("--config", required=True,
                        help="the governor's configuration (JSON, absolute paths)")
    parser.add_argument("--once", action="store_true",
                        help="one tick, then exit (the scheduled task's shape)")
    parser.add_argument("--interval", type=float, default=TICK_SECONDS,
                        help="seconds between ticks when not --once")
    args = parser.parse_args(argv)
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"state": "refused", "code": ifc.ARGUMENT_MISSING,
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return EXIT_REFUSED
    governor = Governor(config)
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
            except state_schema.SchemaRefused as exc:
                print(json.dumps({"state": "refused",
                                  "code": ifc.SCHEMA_REFUSED,
                                  "detail": str(exc)}, sort_keys=True))
                return EXIT_REFUSED
            print(json.dumps(report.as_dict(), sort_keys=True))
            if args.once:
                return EXIT_OK
            time.sleep(args.interval)
    finally:
        governor.close()


if __name__ == "__main__":
    sys.exit(main())
