#!/usr/bin/env python3
"""mission_runner — the three-ticket fixture mission (S-E2Ea WP 1), as data plus one runner.

The mission is the data under `tests/fixtures/mission/`. This module runs it on
the test-only world and answers, per state, what the shipped entry point did:

* `gov/tick.py` is started as a process of its own (`--config <file> --once`),
  and the states about dispatch, the plan gate, the settings reading and the
  blocked ticket are read from that process's store and host, never from a
  module call made in its place;
* the durable tracker is `tests/durable_tracker.JsonTracker` and the durable code
  host is `tests/platform_double.py`'s recorded platform, in either dialect,
  behind the bar's real adapters (`bar/hosts.py`);
* the host is `tests/smoke/host_server.py`, a process this runner starts and
  stops;
* the plan publisher (`core/plan_publish.py`), the readiness reader
  (`core/readiness.py`), the settings preflight (`core/settings_preflight.py`),
  the council replay (`packages/arguspilot/council.py`), the Done ask
  (`done_ask.py`) and the transition wrapper (`transition_wrapper.py`) are
  driven as they ship: the CLI where one exists, the module where the plan's
  dispatcher does not exist yet.

A state whose shipped caller is missing is `owed`: the reading is taken, its
evidence recorded, and the step that owes the caller named. The suite is green
only when every state is either green or red *with a recorded owed_by*; a red
without one fails it.

Faults: `blocked-dispatched`, `duplicate-write` and `unpublished-plan` are
seeded by the variant data; each turns its guard red with its own code.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _PKG / "gov",
              _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import hosts  # noqa: E402
import platform_double  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_plan  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import project_config  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

MISSION_ROOT = _HERE / "fixtures" / "mission"
SCHEMA = "bvh.mission.run/1"
TICK = _PKG / "gov" / "tick.py"
HOST_SERVER = _HERE / "smoke" / "host_server.py"
OPS = _PKG / "ops.py"
PREFLIGHT = _REPO / "core" / "settings_preflight.py"
READINESS = _REPO / "core" / "readiness.py"
COUNCIL = _PKG / "council.py"
DONE_ASK = _PKG / "done_ask.py"
WRAPPER = _PKG / "transition_wrapper.py"
PAGE_WORD = "bvh:page:"
RED_CODES = ("session_started_for_blocked", "duplicate_page",
             "session_started_for_unpublished_plan")
OWED_BY = {"settings-read": "WIRE-A", "plan-gate": "WIRE-A",
           "readiness": "WIRE-A", "page-settle": "WIRE-A",
           "plan-binding": "WIRE-A"}
SEAT = {"seats": {"orchestrator": {"model_scoped": False,
                                   "routes": [{"model": "fake/one"}]}}}
BASE = "b" * 40
RED_HEAD = "a" * 40
REPAIRED = "c" * 40


def load(path=None):
    path = Path(path or MISSION_ROOT / "mission.json")
    return json.loads(path.read_text(encoding="utf-8")), path.parent


def _last_json(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
        except ValueError:
            continue
        if isinstance(body, dict):
            return body
    return None


def _json_stdout(text):
    body = (text or "").strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return _last_json(body)


#: The programs the mission's machine has. The seat preflight reads them from
#: the machine it runs on, and GitHub's runner has neither host, plugin nor
#: scanner; the mission is about the governor, so it brings its own.
MACHINE = gov_kit.MACHINE
#: The smoke's clock step, for one governor process (`smoke/late_clock`).
CLOCK_DIR = _HERE / "smoke" / "late_clock"


def child_env(tmp, offset=None):
    """The kit's one child environment, plus this machine's programs.

    No second copy of the room or the clock step here: `gov_kit.child_env` puts
    `smoke/low_disk` first on the path and `smoke/late_clock` after it when this
    process's clock is stepped (TICK-B's one helper). The mission's own machine
    — the host's version, a skills root, a tools root and the scanner's version
    — is written beside it, because GitHub's runner has none of them.
    """
    extra = (CLOCK_DIR,) if offset else ()
    overrides = ({"BVH_SMOKE_CLOCK_OFFSET_S": "%g" % float(offset)}
                 if offset else {})
    env = gov_kit.child_env(temp=tmp, extra=extra, **overrides)
    machine = Path(tmp) / "machine"
    if machine.is_dir():
        env.update(gov_kit.machine_env(tmp, write=False))
    return env


def run_python(args, tmp, timeout=180, clock_offset=None):
    env = child_env(tmp, clock_offset)
    started = time.perf_counter()
    import py_start
    argv = py_start.start(sys.executable, args[0], args[1:])
    proc = subprocess.run(argv, env=env, cwd=str(tmp), capture_output=True,
                          text=True, timeout=timeout)
    return {"rc": proc.returncode, "out": proc.stdout, "err": proc.stderr[-3000:],
            "seconds": round(time.perf_counter() - started, 3),
            "json": _json_stdout(proc.stdout)}


class World:
    """One mission world: roots, the two files, the host, the configuration."""

    def __init__(self, mission, root, fault=None, host_variant="github"):
        self.mission = mission
        self.host_variant = host_variant
        self.root = Path(root)
        self.fault = fault or {}
        self.roots = gov_kit.Roots()
        self.tmp = Path(self.roots.tmp)
        # a start makes a real worktree under `paths.get("wt")`: the mission
        # keeps that under its own root, where no earlier run's folder stands
        self.saved_wt = os.environ.get("BVH_PATH_WT")
        self.wt = self.tmp / "wt"
        self.wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(self.wt)
        self.db = Path(self.roots.db)
        self.tracker_path = self.tmp / "tracker.json"
        self.host_dir = self.tmp / "host"
        self.host_dir.mkdir(parents=True, exist_ok=True)
        self.host_proc = None
        self.lock_file = self.tmp / "versions.lock.json"
        self.config_path = Path(self.roots.gov) / "config.json"
        self.mission_dir = Path(root)
        self.targets = []
        self._seed()
        self._write_machine()
        self._write_lock()
        self.config()

    # -- the seed ---------------------------------------------------------
    def _seed(self):
        seeds = {}
        for row in self.mission["tickets"].values():
            dependencies = (row["blocked_by"],) if row.get("blocked_by") else ()
            seeds[row["key"]] = {"state": row["state"], "title": row["title"],
                                 "body": row.get("body"),
                                 "dependencies": dependencies}
        self.tracker = durable_tracker.JsonTracker(self.tracker_path,
                                                   seed_tickets=seeds)
        owner = self.mission["tickets"]["owner"]
        body = (self.mission_dir / owner["plan"]).read_text(encoding="utf-8")
        digest = plan_home.digest_of(body)
        self.tracker.plans[owner["key"]] = ifc.PlanView(
            "comment:1", digest, "v1", body)
        self.tracker.comments[owner["key"]] = [ifc.Comment(
            "1", owner["plan_author"], "2026-01-01T00:00:00Z", body=body)]
        self.tracker._save()
        self.roots.migrated_store().close()

    def _write_machine(self):
        """The files the preflight's own observers read; none without a profile."""
        if not os.environ.get("USERPROFILE"):
            return
        gov_kit.machine_env(self.tmp)

    def _write_lock(self):
        gov_kit.machine_lock(self.tmp, environment=child_env(self.tmp),
                             lock=self.lock_file)

    # -- the configuration -------------------------------------------------
    def target(self, name, key=None, lane=None):
        row = self.mission["tickets"][name]
        base = dict(gov_kit.TARGET)
        base.update({"key": key or ("t-" + name),
                     "lane": lane or row["lane"],
                     "tracker_ticket": row["key"],
                     "selection": {"keys": [row["key"]]}})
        return base

    def config(self, targets=None, delay=0.0, bar=None, code_host=None):
        if targets is not None:
            self.targets = list(targets)
        body = self.roots.config(
            targets=self.targets, roster=["fake/one"], lock=str(self.lock_file),
            seats=SEAT, host_ttl_seconds=5, fake_host=str(self.host_dir),
            fake_tracker=str(self.tracker_path),
            # every lane starts in its own folder: the fixture's real clone, and
            # the doubled host answers the commit it holds
            repo_checkout=self.roots.checkout()[0],
            project=str(self.mission_dir / "target.json"),
            # the hash of the bytes the mission's project was accepted at: the
            # governor compares it at start (adapters.read_project)
            project_sha256=__import__("hashlib").sha256(
                (self.mission_dir / "target.json").read_bytes()).hexdigest())
        body["page_ticket"] = adapter_doubles.TICKET
        if bar:
            body["bar"] = bar
        if code_host:
            # the platform double's state in one file: the tick process reads and
            # writes it, and a kill inside a write leaves the object behind
            body["fake_code_host"] = str(code_host)
        delay_file = durable_tracker.delay_path(self.tracker_path)
        if delay:
            delay_file.write_text(json.dumps({"seconds": float(delay)}),
                                  encoding="utf-8")
        elif delay_file.exists():
            delay_file.unlink()
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        return body

    # -- the host ----------------------------------------------------------
    def start_host(self):
        self.host_proc = subprocess.Popen(
            [sys.executable, "-B", str(HOST_SERVER), "--instances",
             str(self.host_dir), "--server-id", "srv-mission"],
            env=child_env(self.tmp), cwd=str(self.tmp), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ready = json.loads(self.host_proc.stdout.readline())
        if not ready.get("ready"):
            raise RuntimeError("the host did not start: %r" % (ready,))
        return ready

    def ask(self, body):
        self.host_proc.stdin.write(json.dumps(body) + "\n")
        self.host_proc.stdin.flush()
        return json.loads(self.host_proc.stdout.readline())

    def sessions(self):
        if self.host_proc is None:
            return {}
        return self.ask({"call": "state"}).get("sessions") or {}

    def lanes_on_host(self):
        return sorted(str(one.get("title") or "") for one in
                      self.sessions().values())

    def stop_host(self):
        if self.host_proc is None:
            return
        try:
            self.ask({"call": "stop"})
        except (OSError, ValueError):
            pass
        try:
            self.host_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.host_proc.kill()
            self.host_proc.wait(timeout=10)
        for handle in (self.host_proc.stdin, self.host_proc.stdout,
                       self.host_proc.stderr):
            try:
                handle.close()
            except (OSError, ValueError, AttributeError):
                pass
        self.host_proc = None

    # -- the shipped governor, as its own process --------------------------
    def tick(self, timeout=180, clock_offset=None):
        """One tick of the shipped governor; `clock_offset` steps its clock.

        The step is the smoke's own sitecustomize (`smoke/late_clock`), put on
        the one process's path: the mission's own clock is not touched, and no
        other tick sees it.
        """
        return run_python([TICK, "--config", self.config_path, "--once"],
                          self.tmp, timeout=timeout, clock_offset=clock_offset)

    def spawn_tick(self):
        import py_start
        return subprocess.Popen(
            py_start.start(sys.executable, TICK,
                           ["--config", str(self.config_path), "--once"]),
            env=child_env(self.tmp), cwd=str(self.tmp),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    @staticmethod
    def close_proc(proc):
        for handle in (proc.stdin, proc.stdout, proc.stderr):
            try:
                handle.close()
            except (OSError, ValueError, AttributeError):
                pass

    # -- the store ---------------------------------------------------------
    def rows(self, sql, args=()):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def count(self, sql, args=()):
        rows = self.rows(sql, args)
        return int(rows[0]["n"]) if rows else 0

    def ledger(self):
        return ledger_module.Ledger.open(self.db)

    def page_rows(self):
        return self.tracker.page_comments(adapter_doubles.TICKET, PAGE_WORD)

    def close(self):
        self.stop_host()
        self.roots.close()
        if self.saved_wt is None:
            os.environ.pop("BVH_PATH_WT", None)
        else:
            os.environ["BVH_PATH_WT"] = self.saved_wt


# -- the states ------------------------------------------------------------
def _stored_schema_version(world):
    """The store's own `schema_version` row (J-b): not PRAGMA user_version, which
    this schema does not keep."""
    conn = sqlite3.connect(str(world.db))
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE "
                           "key='schema_version'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    try:
        return int(row[0]) if row is not None else None
    except (TypeError, ValueError):
        return None


def state_onboard(world, ctx):
    record = run_python([OPS, "init", "--state", world.roots.state, "--config",
                         world.mission_dir / "target.json", "--db", world.db],
                        world.tmp)
    init_file = Path(world.roots.state) / "init.json"
    body = json.loads(init_file.read_text(encoding="utf-8")) if init_file.is_file() else {}
    reading = {"rc": record["rc"], "init": bool(body.get("initialized")),
               "config_sha256": body.get("config_sha256"),
               "db": world.db.is_file(),
               "control_version": _stored_schema_version(world)}
    ok = (record["rc"] == 0 and reading["init"] and reading["db"]
          and reading["config_sha256"]
          # J-b: the store's schema version is the one this tree ships, read
          # from its own number, not from whatever the file says
          and reading["control_version"] == state_schema.CONTROL_VERSION)
    return {"ok": ok, "reading": reading,
            "code": None if ok else "onboard_refused"}


def state_settings(world, ctx):
    complete = run_python([PREFLIGHT, "--input",
                           world.mission_dir / world.mission["settings"]["complete"]],
                          world.tmp)
    missing = run_python([PREFLIGHT, "--input",
                          world.mission_dir / world.mission["settings"]["missing"]],
                         world.tmp)
    body = missing["json"] or {}
    reading = {"complete_rc": complete["rc"],
               "complete_ok": (complete["json"] or {}).get("ok"),
               "missing_rc": missing["rc"], "missing_code": body.get("code"),
               "detail": body.get("detail"), "counted": body.get("counted")}
    ok = (complete["rc"] == 0 and (complete["json"] or {}).get("ok") is True
          and missing["rc"] == 1 and body.get("code") == "policy_refused"
          and "no_deletion" in str(body.get("detail") or "")
          and (body.get("counted") or {}).get("absent") == 1)
    return {"ok": ok, "reading": reading,
            "code": None if ok else "settings_refusal_missing"}


def state_preflight_dispatch(world, ctx):
    """The recorded refusal is obeyed, and the governor does not read settings."""
    import dispatch as dispatch_module
    world.config(targets=[world.target("blocker", key="t-refused",
                                       lane="mission/refused")])
    store = world.ledger()
    try:
        dispatch_module.record_preflight(store, store.connection(), "t-refused",
                                         "refused",
                                         detail="one mandatory setting missing")
    finally:
        store.close()
    run = world.tick()
    report = run["json"] or {}
    dispatch = report.get("dispatch") or {}
    lanes = world.lanes_on_host()
    refusals = [one for one in (dispatch.get("refused") or ())
                if one.get("target") == "t-refused"]
    settings_events = world.count(
        "SELECT COUNT(*) AS n FROM events WHERE entity_type='settings_preflight'")
    reading = {"rc": run["rc"], "dispatch_state": dispatch.get("state"),
               "refused": refusals, "lanes": lanes,
               "settings_events": settings_events,
               "refused_in_store": world.rows(
                   "SELECT payload FROM events WHERE entity_type='preflight' "
                   "AND entity_id='t-refused' ORDER BY seq DESC LIMIT 1")}
    obeyed = bool(refusals) and not any("mission/refused" in one for one in lanes)
    if not obeyed:
        return {"ok": False, "reading": reading,
                "code": "recorded_refusal_not_obeyed"}
    if not settings_events:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["settings-read"],
                "code": "governor_did_not_read_settings"}
    return {"ok": True, "reading": reading, "code": None}


def _ensure_ticket(store, key, title):
    conn = store.connection()
    if conn.execute("SELECT 1 FROM tickets WHERE key=?", (key,)).fetchone() \
            is None:
        store.create_ticket(conn, key, title)
    return key


def state_plan_publish(world, ctx):
    """The publisher and the council, on the mission's own store and tracker."""
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    owner = world.mission["tickets"]["owner"]
    row = world.mission["tickets"]["generated"]
    tracker = world.tracker
    before = tracker.read_plan(owner["key"])
    before_comments = len(tracker.read_comments(owner["key"]))
    store = world.ledger()
    try:
        _ensure_ticket(store, owner["key"], owner["title"])
        _ensure_ticket(store, row["key"], row["title"])
        resolution = plan_home.existing_or_draft(
            tracker, store, store.connection(), owner["key"],
            config["plan_home"], config=config, lane=owner["lane"])
        answered = plan_publish.dispatchable(store.connection(), tracker,
                                             owner["key"], store=store)
        body = (world.mission_dir / owner["plan"]).read_text(encoding="utf-8")
        published = plan_publish.publish(
            tracker, store, owner["key"], body, config, lane=owner["lane"],
            base_version=before.version or "")
        after = tracker.read_plan(owner["key"])
        v1 = jira_plan.document_text(
            (world.mission_dir / row["draft"]).read_text(encoding="utf-8"))
        drafted = plan_home.drafted(store, store.connection(), row["key"], v1,
                                    config["plan_home"], "")
        first = plan_publish.publish(tracker, store, row["key"], v1, config,
                                     lane=row["lane"], base_version="",
                                     generated=True)
        cap = jira_plan.document_text(
            (world.mission_dir / "plans" / "generated-cap.txt")
            .read_text(encoding="utf-8"))
        cap_digest = plan_home.digest_of(cap)
        store.record_plan(store.connection(), "plan-%s" % cap_digest[:24],
                          row["key"], "comment:draft-%s" % cap_digest[:8],
                          cap_digest, state="DRAFT", digest_source="drafted")
    finally:
        store.close()
    challenge = run_python([COUNCIL, "replay", "--case",
                            world.mission_dir / world.mission["council"]["challenge"],
                            "--db", world.db, "--ticket", row["key"]], world.tmp)
    store = world.ledger()
    try:
        # the assertion hook (S3-O3): the plan the challenge sent back is not
        # dispatched -- the gate on it is refused, so the revision is the only
        # text a lane can be bound to
        try:
            refused = plan_publish.dispatchable(store.connection(), tracker,
                                                row["key"], store=store)
            challenged = {"dispatched": getattr(refused, "digest", None)}
        except Exception as exc:               # noqa: BLE001 - the reading
            challenged = {"code": getattr(exc, "code", None),
                          "detail": str(exc)[:300]}
        v2 = jira_plan.document_text(
            (world.mission_dir / row["revision"]).read_text(encoding="utf-8"))
        second = plan_publish.publish(tracker, store, row["key"], v2, config,
                                      lane=row["lane"],
                                      base_version=first.version or "",
                                      generated=True)
    finally:
        store.close()
    passed = run_python([COUNCIL, "replay", "--case",
                         world.mission_dir / world.mission["council"]["pass"],
                         "--db", world.db, "--ticket", row["key"]], world.tmp)
    store = world.ledger()
    try:
        answer = plan_publish.dispatchable(store.connection(), tracker,
                                           row["key"], store=store)
        dispatched = {"digest": answer.digest}
    except Exception as exc:                       # noqa: BLE001 - the reading
        dispatched = {"code": getattr(exc, "code", None),
                      "detail": str(exc)[:300]}
    finally:
        store.close()
    # the ledger's current plan moved and the home's text did not: the locator no
    # longer names it, so the gate must refuse -- the half a digest alone cannot
    # see
    store = world.ledger()
    try:
        plan_home.record_current(
            store, store.connection(), row["key"],
            digest=str(dispatched.get("digest") or ""),
            locator="comment:moved-%s" % world.mission["mission_id"][-8:],
            version="v-moved", author_source="acct-owner",
            cause="owner_plan_consumed", at="2026-12-24T12:00:00Z")
        again = plan_publish.dispatchable(store.connection(), tracker,
                                          row["key"], store=store)
        locator_moved = {"digest": getattr(again, "digest", None)}
    except Exception as exc:                       # noqa: BLE001 - the reading
        locator_moved = {"code": getattr(exc, "code", None),
                         "detail": str(exc)[:300]}
    finally:
        store.close()
    rounds = world.rows("SELECT artifact_hash, verdict FROM plan_rounds "
                        "ORDER BY rowid")
    reading = {"owner_resolution": getattr(resolution, "status", None),
               "owner_digest": answered.digest,
               "owner_same_digest": answered.digest == after.digest == before.digest,
               "owner_publish": getattr(published, "status", None),
               "owner_comments": [before_comments,
                                  len(tracker.read_comments(owner["key"]))],
               "draft_status": (drafted or {}).get("status"),
               "first": getattr(first, "status", None),
               "challenge_rc": challenge["rc"],
               "challenge_code": (challenge["json"] or {}).get("code"),
               "challenge_verdict": (challenge["json"] or {}).get("verdict"),
               "challenge_action": (challenge["json"] or {}).get("action"),
               "second": getattr(second, "status", None),
               "challenged_dispatch": challenged,
               "pass_rc": passed["rc"],
               "pass_verdict": (passed["json"] or {}).get("verdict"),
               "rounds": rounds, "dispatchable": dispatched,
               "locator_moved": locator_moved}
    sent_back = any(one["verdict"] != "PASS" for one in rounds)
    approved = any(one["verdict"] == "PASS"
                   and one["artifact_hash"] == dispatched.get("digest")
                   for one in rounds)
    landed = ("LANDED", "PUBLISHED")
    moved_refused = (locator_moved.get("code") == "plan_publish_refused"
                     and "has moved" in str(locator_moved.get("detail")))
    ok = (str(reading["owner_resolution"]).upper() == "EXISTING"
          and reading["owner_same_digest"]
          and str(reading["owner_publish"]).upper() == "CONFLICT"
          and reading["owner_comments"][0] == reading["owner_comments"][1]
          and str(reading["first"]).upper() in landed
          and str(reading["second"]).upper() in landed
          and reading["challenge_verdict"] in ("FAIL", "NOT CONVERGED")
          and sent_back and reading["pass_verdict"] == "PASS" and approved
          and moved_refused)
    if not ok:
        rest = (str(reading["owner_resolution"]).upper() == "EXISTING"
                and reading["owner_same_digest"]
                and str(reading["first"]).upper() in landed
                and str(reading["second"]).upper() in landed
                and reading["pass_verdict"] == "PASS" and approved)
        return {"ok": False, "reading": reading,
                "code": "plan_locator_not_compared" if rest
                else "plan_publish_or_council_short"}
    return {"ok": True, "reading": reading, "code": None}


def state_plan_gate_dispatch(world, ctx):
    """The governor dispatches on the published plan, and never on an unpublished one."""
    owner = world.mission["tickets"]["owner"]
    row = world.mission["tickets"]["generated"]
    tracker = world.tracker
    world.config(targets=[world.target("owner"), world.target("generated")])
    run = world.tick()
    dispatch = (run["json"] or {}).get("dispatch") or {}
    started = {one.get("target"): one for one in (dispatch.get("started") or ())}
    generated_plan = tracker.read_plan(row["key"])
    bindings = world.rows(
        "SELECT entity_id, payload FROM events WHERE entity_type='run' "
        "ORDER BY seq")
    reading = {"rc": run["rc"],
               "dispatch_state": dispatch.get("state"),
               "refused": [one for one in (dispatch.get("refused") or ())
                           if one.get("target") in ("t-owner", "t-generated")],
               "generated_home": {"digest": generated_plan.digest,
                                  "version": generated_plan.version},
               "plan_events": world.count(
                   "SELECT COUNT(*) AS n FROM events WHERE "
                   "entity_type='plan_current' AND entity_id=?",
                   (row["key"],)),
               "started": {key: {"plan": one.get("plan"),
                                 "session": one.get("session_id")}
                           for key, one in started.items()},
               "run_bindings": bindings,
               "lanes": world.lanes_on_host()}
    generated_started = "t-generated" in started
    owner_bound = (started.get("t-owner") or {}).get("plan")
    if generated_started:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["plan-gate"],
                "code": "session_started_for_unpublished_plan"}
    if not owner_bound:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["plan-binding"],
                "code": "run_bound_without_plan_digest"}
    return {"ok": True, "reading": reading, "code": None}


def state_blocked_readiness(world, ctx):
    import readiness
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    document = readiness.scan(world.tracker, config)
    answer = readiness.judge(document)
    path = world.tmp / "readiness-graph.json"
    path.write_text(json.dumps(document.as_dict(), indent=1, sort_keys=True),
                    encoding="utf-8")
    cli = run_python([READINESS, "--graph", path], world.tmp)
    blocked = world.mission["tickets"]["blocked"]
    cyclic = [world.mission["tickets"][one] for one in ("cyclic_a", "cyclic_b")]
    cycle_keys = {one["key"] for one in cyclic}
    rows = answer.as_dict().get("blocked") or ()
    cycle_rows = [one for one in rows if one.get("key") in cycle_keys]
    reading = {"status": answer.status, "exit": cli["rc"],
               "blocked": [one for one in rows if blocked["key"] == one.get("key")],
               "cycle": cycle_rows,
               "cli": cli["json"]}
    named = json.dumps(reading["blocked"]) if reading["blocked"] else ""
    # a cycle is a block too: both members named, each with the chain
    cycle_named = json.dumps(cycle_rows)
    in_cycle = (len(cycle_rows) == 2
                and all(one.get("reason") == "cycle" for one in cycle_rows)
                and all(key in cycle_named for key in cycle_keys))
    ok = (bool(reading["blocked"]) and cli["rc"] == 0
          and blocked["key"] in named and blocked["blocked_by"] in named
          and in_cycle)
    return {"ok": ok, "reading": reading,
            "code": None if ok else "blocked_ticket_read_as_ready"}


def state_blocked_dispatch(world, ctx):
    """The governor must start nothing for a ticket readiness calls BLOCKED.

    The reading now also carries the tick's own answer for the target (its
    refusal code or no-start reason): "no session appeared" alone passed while
    six dispatch gates were switched off, because a pause that starts nothing
    looks the same as a refusal (audit-2's E2E-1#0). The state is green only
    when nothing started *and* the answer names readiness; a tick that refused
    for another reason, or did not answer at all, is not this state's green.
    """
    blocked = world.mission["tickets"]["blocked"]
    world.config(targets=[world.target("blocked")])
    run = world.tick()
    dispatch = (run["json"] or {}).get("dispatch") or {}
    lanes = world.lanes_on_host()
    dispatched = any(blocked["lane"] in one for one in lanes)
    answers = [one for one in (dispatch.get("refused") or [])
               + (dispatch.get("no_start") or [])
               if isinstance(one, dict) and one.get("target") == "t-blocked"]
    answer = answers[0] if answers else None
    code = (answer or {}).get("code") or ""
    reading = {"rc": run["rc"], "lanes": lanes, "blocked_lane": blocked["lane"],
               "dispatch_state": dispatch.get("state"),
               "started": [one for one in (dispatch.get("started") or ())
                           if one.get("target") == "t-blocked"],
               "answer": answer,
               "readiness": "BLOCKED (state blocked-readiness)"}
    if dispatched:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["readiness"],
                "code": "session_started_for_blocked"}
    if not code.startswith("readiness_"):
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["readiness"],
                "code": "blocked_answer_missing"}
    return {"ok": True, "reading": reading, "code": None}


def state_kill_page(world, ctx):
    """K1: killed inside a page's remote write, before the reply was read."""
    blocker = world.mission["tickets"]["blocker"]["key"]
    world.config(targets=[world.target("blocker")])
    world.tracker.finish(blocker, "Done")
    warm = world.tick()
    changed = Path(world.roots.release) / "gov" / "tick.py"
    changed.write_text("changed by the mission's K1\n", encoding="utf-8")
    world.config(delay=3.0)
    before = len(world.page_rows())
    proc = world.spawn_tick()
    landed = False
    deadline = time.time() + 60
    while time.time() < deadline:
        if len(world.page_rows()) > before:
            landed = True
            break
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=30)
    world.close_proc(proc)
    killed = {"pid": proc.pid, "rc": proc.returncode, "landed": landed}
    world.config(delay=0.0)
    restarts = [world.tick() for _ in range(2)]
    rows = world.page_rows()
    keys = [one.get("key") for one in rows]
    intents = world.rows("SELECT state, COUNT(*) AS n FROM remote_write_intents "
                         "GROUP BY state")
    integrity = world.rows("PRAGMA integrity_check")
    open_intents = [one for one in intents
                    if str(one.get("state")) in ("INTENDED", "WRITTEN",
                                                 "OUTCOME_UNKNOWN")]
    reading = {"warm_rc": warm["rc"], "kill": killed, "page_comments": len(rows),
               "keys_unique": len(keys) == len(set(keys)),
               "restart_rcs": [one["rc"] for one in restarts],
               "intents": intents, "open_intents": open_intents,
               "integrity": integrity,
               "owed": [{"id": "page-settle", "owes": OWED_BY["page-settle"],
                         "why": "the page intent is settled by the case "
                                "'page-settle'; this state only counts the "
                                "comment"}]}
    ok = (landed and killed["rc"] not in (0, None) and len(rows) == before + 1
          and reading["keys_unique"]
          and all(one["rc"] == 0 for one in restarts)
          and integrity and integrity[0].get("integrity_check") == "ok")
    return {"ok": ok, "reading": reading,
            "code": None if ok else "page_not_settled_after_kill"}


def state_page_settle(world, ctx):
    """A page left open by a kill settles, and never twice.

    The condition is gone (the release file is the installed one again), nobody
    asks for that key again, and the killed writer's lease is settled by the one
    rule: a dead owner is not a live one. Two shapes are read and either may
    happen:

    * **reclaimed** — the killed writer reads dead, and its remote-write lease
      is reclaimed at the restart (LED-4 R24: the death is shown, the lookup
      does not wait the lease out); the first tick confirms the row with `sent`
      false;
    * **waited** — a lease whose owner still reads alive refuses each tick with
      `lease_held`, and once the lease has ended the next tick looks the key up
      and confirms it. A lease that still stands is named by every tick inside
      it, and the wait is the governor's clock moved past `ends_at` — the same
      tick, at the time it would run — so the state does not sleep a minute for
      it.

    The failure either way is a second write: a key that was written twice, or a
    settle whose lookup sent again.

    The page may be the one a state before this left open (the mission's K1);
    when the world holds none, this state makes one the same way, so it proves
    the same thing alone as in the order.
    """
    # the installed text the world wrote (`Roots.files`), written back the same
    # way its manifest hashed it (the platform's own line ending included)
    installed = str(world.roots.files["gov/tick.py"])
    release = Path(world.roots.release) / "gov" / "tick.py"
    # the precondition: the condition is gone, whatever a state before left here
    release.write_text(installed, encoding="utf-8")
    blocker = world.mission["tickets"]["blocker"]["key"]
    world.config(targets=[world.target("blocker")])
    world.tracker.finish(blocker, "Done")
    open_states = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
    open_pages = [one for one in world.rows(
        "SELECT intent_id, key, state, kind FROM remote_write_intents")
        if str(one.get("kind")) == "page" and str(one.get("state")) in open_states]
    made = None
    if not open_pages:
        world.tick()
        release.write_text(installed + "# changed by the mission's "
                                      "page-settle\n", encoding="utf-8")
        world.config(delay=3.0)
        before = len(world.page_rows())
        proc = world.spawn_tick()
        landed = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if len(world.page_rows()) > before:
                landed = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)
        world.close_proc(proc)
        world.config(delay=0.0)
        made = {"landed": landed, "kill_rc": proc.returncode}
    release.write_text(installed, encoding="utf-8")
    comments = world.page_rows()
    # the ticks after the kill read the settle in whichever of its two shapes the
    # product takes: a *dead* writer's lease is reclaimed at the restart (LED-4
    # R24: the death is shown, and the lookup does not wait the minute out), and
    # a lease whose owner still reads alive refuses each tick with `lease_held`
    inside = [world.tick() for _ in range(4)]
    held_rows = world.rows("SELECT id, owner_id, state, ends_at FROM leases "
                           "WHERE kind='remote_write' ORDER BY ends_at DESC")
    held = [one for one in held_rows if str(one.get("state")) == "held"]
    settled = []
    for run in inside:
        body = ((run.get("json") or {}).get("dispatch") or {}).get(
            "settled_writes") or {}
        for one in body.get("settled") or ():
            settled.append({"key": one.get("key"),
                            "state": one.get("state"),
                            "sent": bool(one.get("sent")),
                            "reason": str(one.get("reason") or "")[:120]})
    waited = [one for one in settled if "lease_held" in one["reason"]]
    confirmed = [one for one in settled
                 if str(one["state"]) in ("LANDED", "CONFIRMED")]
    path = "waited" if waited else ("reclaimed" if confirmed else None)
    # the lease's own end: the clock is moved past it, never a shorter lease rule
    offset = 0.0
    if held:
        import datetime
        ends = max(str(one["ends_at"]) for one in held)
        end = datetime.datetime.strptime(ends, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        offset = max(0.0, (end - now).total_seconds()) + 2.0
    after = [world.tick(clock_offset=offset) for _ in range(2)]
    # r30: each after-tick is read as it happened -- the key, the row's state,
    # and the writer's **full** reason (the store's own code and its pid list
    # travel in it since core/remote_writes.reconcile carries `exc.detail`).
    # Before this the reading kept only the four ticks inside the lease, so an
    # after-tick that refused said nothing at all and its cause was a guess.
    after_settled = []
    for run in after:
        body = ((run.get("json") or {}).get("dispatch") or {}).get(
            "settled_writes") or {}
        for one in body.get("settled") or ():
            after_settled.append({"key": one.get("key"),
                                  "state": one.get("state"),
                                  "sent": bool(one.get("sent")),
                                  "reason": str(one.get("reason") or "")})
    # the store's own words beside them: the leases and the processes each one
    # recorded, with the creation times the death test reads
    after_leases = world.rows(
        "SELECT l.id, l.kind, l.owner_id, l.state, l.ends_at, p.pid, "
        "p.created_at FROM leases l LEFT JOIN lease_processes p "
        "ON p.lease_id = l.id WHERE l.kind = 'remote_write' "
        "ORDER BY l.ends_at DESC")
    intents = world.rows("SELECT kind, state, COUNT(*) AS n FROM "
                         "remote_write_intents GROUP BY kind, state")
    results = world.rows("SELECT outcome, COUNT(*) AS n FROM remote_write_results "
                         "GROUP BY outcome")
    rows = world.page_rows()
    keys = [one.get("key") for one in rows]
    left = [one for one in intents if str(one.get("state")) in open_states]
    reading = {"page_made_here": made, "page_comments": len(rows),
               "page_comment_keys": keys[0:4],
               "keys_unique": len(keys) == len(set(keys)),
               "ticks_inside": len(inside),
               "tick_rcs": [one["rc"] for one in inside],
               "lease": held, "named_the_lease": waited,
               "path": path, "settled": settled[:8],
               "waited_ticks": len(waited),
               "clock_offset_s": round(offset, 1),
               "ticks_after_the_lease": len(after),
               "after_rcs": [one["rc"] for one in after],
               "after_settled": after_settled,
               "after_leases": after_leases,
               "intents": intents, "results": results, "open": left,
               "condition": "the release file is back to its installed text"}
    if left:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_intent_not_settled"}
    if not rows:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_never_written"}
    if path is None:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_settle_not_named"}
    if path == "waited" and len(waited) < len(inside):
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_settle_wait_unnamed"}
    if held and len(waited) < len(inside):
        # the sprint-2 rule kept beside the new one: a lease that still stands
        # after the ticks inside it is named by every one of them; a lease the
        # first restart reclaimed leaves no wait to name, and `left` says the
        # intent settled there
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_settle_wait_unnamed"}
    if path == "reclaimed" and any(one["sent"] for one in confirmed):
        # the row closed on a lookup, and the lookup wrote nothing: a settle that
        # sends again is the duplicate write the kill is there to catch
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_settle_wrote_again"}
    if not reading["keys_unique"]:
        return {"ok": False, "reading": reading, "owed_by": OWED_BY["page-settle"],
                "code": "page_written_twice"}
    return {"ok": True, "reading": reading, "code": None}


def state_kill_spool(world, ctx):
    """K2: killed inside the spool drain; each request is answered once."""
    world.config(targets=[])
    blocker = world.mission["tickets"]["blocker"]["key"]
    requests = []
    for number in range(20):
        request = ifc.StateRequest(request_id="mission-k2-%d" % number,
                                   sid="mission-k2", verb="reconcile",
                                   register_revision=0,
                                   payload={"ticket_key": blocker})
        state_service.write_request(Path(world.roots.spool), request)
        requests.append(request.request_id)
    proc = world.spawn_tick()
    wal = Path(str(world.db) + "-wal")
    deadline = time.time() + 60
    wrote = False
    while time.time() < deadline:
        if wal.exists() and wal.stat().st_size > 0:
            wrote = True
            break
        if proc.poll() is not None:
            break
        time.sleep(0.01)
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=30)
    world.close_proc(proc)
    killed = {"pid": proc.pid, "rc": proc.returncode, "wal_waited": wrote}
    runs = [world.tick() for _ in range(2)]
    answers = [state_service.answer_path(Path(world.roots.spool), "mission-k2",
                                         one) for one in requests]
    bodies = []
    for one in answers:
        if Path(one).is_file():
            bodies.append(json.loads(Path(one).read_text(encoding="utf-8")))
    ids = [one.get("request_id") for one in bodies]
    integrity = world.rows("PRAGMA integrity_check")
    reading = {"kill": killed, "requests": len(requests),
               "answered": len(bodies), "unique_ids": len(set(ids)) == len(ids),
               "restart_rcs": [one["rc"] for one in runs],
               "integrity": integrity}
    ok = (wrote and killed["rc"] not in (0, None)
          and len(bodies) == len(requests) and reading["unique_ids"]
          and all(one["rc"] == 0 for one in runs)
          and integrity and integrity[0].get("integrity_check") == "ok")
    return {"ok": ok, "reading": reading,
            "code": None if ok else "spool_request_lost_or_doubled"}


CLOSURE_ITEM = "the check is green"
CLOSURE_COMMIT = "a" * 40
CLOSURE_TREE = "c" * 40
CLOSURE_VERDICT = "AB-MISSION-1"
CLOSURE_NONCLOSING = "AB-MISSION-2"
CLOSURE_AT = "2026-12-24T12:00:00Z"


def _closure_seeds(store, ticket):
    """The three things the record builder reads, each by its own writer.

    A ticket's text is the tracker's (the owner writes it there; the mission's
    tracker is the fixture's file, so its body is seeded with the ticket). The
    arms and the verdict go through the ledger's own A/B writers (what
    `ab_store.store` writes in a sprint), and the receipt through `ReceiptStore`.
    """
    import receipt_store
    conn = store.connection()
    manifest = "e" * 64
    if conn.execute("SELECT 1 FROM ab_runs WHERE id='AB-A-1'").fetchone() is None:
        store.record_ab_run(conn, "AB-A-1", "A", "1" * 40, manifest,
                            sprint="mission", status="complete",
                            at=CLOSURE_AT)
        store.record_ab_run(conn, "AB-B-1", "B", "2" * 40, manifest,
                            sprint="mission", status="complete",
                            at=CLOSURE_AT)
        store.record_ab_run(conn, "AB-A-2", "A", "1" * 40, manifest,
                            sprint="mission", status="complete",
                            attempt_no=2, at=CLOSURE_AT)
    if conn.execute("SELECT 1 FROM ab_verdicts WHERE id=?",
                    (CLOSURE_VERDICT,)).fetchone() is None:
        store.record_verdict(conn, CLOSURE_VERDICT, "mission", "AB-A-1",
                             "1" * 40, "PASS", ["docs/mission.md"],
                             b_run="AB-B-1", b_tree_sha="2" * 40,
                             a_repeat_run="AB-A-2", planted_checked=1,
                             items=((None, "docs/mission.md", "same"),),
                             at=CLOSURE_AT)
    if conn.execute("SELECT 1 FROM ab_verdicts WHERE id=?",
                    (CLOSURE_NONCLOSING,)).fetchone() is None:
        # the same arms, an item that measured nothing: a verdict that does not
        # close, and a record is issued for one that does and no other
        store.record_verdict(conn, CLOSURE_NONCLOSING, "mission", "AB-A-1",
                             "1" * 40, "NOT_MEASURED", ["docs/mission.md"],
                             items=((None, "docs/mission.md", "not_measured"),),
                             at=CLOSURE_AT)
    if conn.execute("SELECT 1 FROM receipts WHERE id='r-closure-1'").fetchone() \
            is None:
        receipt_store.ReceiptStore(store).issue(ifc.Receipt(
            receipt_id="r-closure-1", ticket_key=ticket,
            acceptance_item=CLOSURE_ITEM, assignment_id="assign-closure-1",
            provider_kind="command", provider_id="prov-closure-1",
            origin="governor", input_hash="f" * 64, artifact_hash="0" * 64,
            tree_hash=CLOSURE_TREE, observed_tree_hash=CLOSURE_TREE,
            terminal_status="passed", verified_tree=CLOSURE_TREE,
            issued_by="governor", issued_at=CLOSURE_AT))


def _closure_residual(store):
    """The residual source the record reads, in the shape P03 answers with.

    `ClosureRecord.issue` takes the source from its caller (never a closer's
    list, CLO-3); the mission binds the record module's own scene source, which
    answers P03's shape with no residuals. P03's own check is exercised through
    `gov/closing.py` and its tests; here the subject is the builder.
    """
    import closure_record
    return closure_record.scene_residual([])


def _closure_ask(records, ticket, verdict_id, residual=None):
    """One issue call, its record or its named refusal."""
    import closure_record
    try:
        issued = records.issue(ticket, CLOSURE_COMMIT, CLOSURE_TREE,
                              ruling_id=closure_record.owner_rule.NONE,
                              verdict_id=verdict_id, residual=residual,
                              at=CLOSURE_AT)
        return {"record_hash": getattr(issued.record, "record_hash", None)}
    except Exception as exc:                       # noqa: BLE001 - the reading
        return {"code": getattr(exc, "code", None), "detail": str(exc)[:300]}


def state_closure_done(world, ctx):
    """The closure record through the shipped builder, then the Done ask."""
    import closure_record
    import grant_register
    owner = world.mission["tickets"]["owner"]["key"]
    blocker = world.mission["tickets"]["blocker"]["key"]
    store = world.ledger()
    try:
        _ensure_ticket(store, owner, world.mission["tickets"]["owner"]["title"])
        _closure_seeds(store, owner)
        records = closure_record.ClosureRecord(
            store, world.tracker, grant_register.AuthorityRegister(store))
        residual = _closure_residual(store)
        issued = _closure_ask(records, owner, CLOSURE_VERDICT, residual)
        # an acceptance item with no passed receipt at the tree stops the record
        unbound = _closure_ask(records, blocker, CLOSURE_VERDICT, residual)
        # and so does a verdict that does not close
        nonclosing = _closure_ask(records, blocker, CLOSURE_NONCLOSING,
                                  residual)
        record = records.current(owner)
    finally:
        store.close()
    asked = run_python([DONE_ASK, "--db", world.db, "--ticket", owner],
                       world.tmp)
    refused = run_python([DONE_ASK, "--db", world.db, "--ticket", blocker],
                         world.tmp)
    close_scene = run_python([WRAPPER, "--scene",
                              world.mission_dir / world.mission["scenes"]["close"]],
                             world.tmp)
    transcript = run_python([WRAPPER, "--scene",
                             world.mission_dir / world.mission["scenes"]["transcript"]],
                            world.tmp)
    record_hash = getattr(record, "record_hash", None)
    reading = {"issued": issued, "record_hash": record_hash,
               "verdict_id": getattr(record, "verdict_id", None),
               "unbound": unbound, "nonclosing": nonclosing,
               "ask_rc": asked["rc"], "ask": asked["json"],
               "refused_rc": refused["rc"],
               "refused_code": (refused["json"] or {}).get("code"),
               "refused_record": (refused["json"] or {}).get("record_hash"),
               "close_rc": close_scene["rc"], "close": close_scene["json"],
               "transcript_rc": transcript["rc"],
               "transcript_code": (transcript["json"] or {}).get("code")}
    ok = (bool(record_hash) and issued.get("record_hash") == record_hash
          and unbound.get("code") == "item_unbound"
          and nonclosing.get("code") == "verdict_not_usable"
          and asked["rc"] == 0
          and (asked["json"] or {}).get("record_hash") == record_hash
          and refused["rc"] == 1
          and (refused["json"] or {}).get("ok") is False
          and reading["refused_record"] is None
          and reading["close_rc"] == 0
          and (reading["close"] or {}).get("state") == "CONFIRMED"
          and reading["transcript_rc"] == 1
          and reading["transcript_code"] == ifc.TRANSCRIPT_NOT_APPROVAL)
    if not ok:
        if nonclosing.get("code") != "verdict_not_usable":
            code = "nonclosing_verdict_issued"
        elif unbound.get("code") != "item_unbound":
            code = "unbound_item_issued"
        else:
            code = "closure_or_done_not_held"
        return {"ok": False, "reading": reading, "code": code}
    return {"ok": True, "reading": reading, "code": None}


def state_renderers(world, ctx):
    # the words below are read against a store that has ticked: a tick of its own
    # makes the state the same alone as in the order
    first = world.tick()
    status = run_python([OPS, "status", "--state", world.roots.state,
                         "--db", world.db], world.tmp)
    imported = world.rows("SELECT sid AS id FROM sessions ORDER BY rowid")
    sid = (imported[0]["id"] if imported else "ops")
    nxt = run_python([OPS, "next", "--state", world.roots.state, "--db",
                      world.db, "--sid", sid, "--tickets",
                      ",".join(world.mission["tickets"][one]["key"]
                               for one in ("owner", "generated"))], world.tmp)
    # the words, not only the exit: a store with no tick must be told so, and
    # the mission's own store (which has ticked) must read OK -- a status that
    # says OK for a tick that was never written is a false statement to the owner
    empty_db = world.tmp / "renderers-empty.db"
    if empty_db.exists():
        empty_db.unlink()
    ledger_module.Ledger.create(str(empty_db),
                                at="2026-01-01T00:00:00Z").close()
    empty = run_python([OPS, "status", "--state", world.roots.state,
                        "--db", empty_db], world.tmp)
    body = status["json"] or {}
    live = {one.get("name"): one.get("state")
            for one in (body.get("rows") or ())}
    blank = {one.get("name"): one.get("state")
             for one in ((empty["json"] or {}).get("rows") or ())}
    reading = {"status_rc": status["rc"], "status_ok": body.get("ok"),
               "status_keys": sorted(body)[:12], "next_rc": nxt["rc"],
               "sid": sid, "next": nxt["json"],
               "last_tick": live.get("last_tick"),
               "empty_rc": empty["rc"],
               "empty_last_tick": blank.get("last_tick")}
    ok = (status["rc"] == 0 and body.get("ok") is True and nxt["rc"] == 0
          and (nxt["json"] or {}).get("ok") is True
          and reading["last_tick"] == "OK"
          and reading["empty_last_tick"] == "NOT_RECORDED")
    if not ok:
        words = (status["rc"] == 0 and body.get("ok") is True and nxt["rc"] == 0)
        return {"ok": False, "reading": reading,
                "code": "status_word_wrong" if words
                else "renderers_did_not_answer"}
    return {"ok": True, "reading": reading, "code": None}


def _bar_world(world, dialect):
    """One platform, one PR at the red head, and the host adapter over it.

    Both dialects use the sprint branch (`integration/...`): the bar judges
    `main` and sprint branches only (r36, a named limit), and since O50 (r47) a
    ref is resolved to its commit before a blob is read, so the double no longer
    needs a name without a slash. The Bitbucket arm adds the repository's own
    rule at that ref: it states the approval count as `require_approvals_to_merge`,
    a name the GitHub seed does not need (its count rides on `pr_only`).
    """
    import platform_double
    state = platform_double.platform()
    base_ref = platform_double.BASE_BRANCH
    if dialect != "github":
        state.branches[base_ref] = platform_double.BASE_SHA
        state.present[base_ref] = set(
            state.present[platform_double.BASE_BRANCH]) | {
                "required_approvals"}
    state.branches["step/7"] = platform_double.HEAD_SHA
    number = state.add_pr("step/7", base_ref, "a change", "")
    # the required-job inventory the bar reads at the base (S5's manifest)
    state.blobs["blob-manifest"] = (
        b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
    state.blobs["blob-prepush"] = (
        b'{"schema": "bvh.prepush/1", "python": "3.10", '
        b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
        b'"jobs": []}')
    state.blobs["blob-workflow"] = (
        b"name: suites\njobs:\n  suites:\n    runs-on: fixture\n")
    # the base's own files: the inventory the bar reads for both the base ref and
    # the head's tree, so a commit that changes the README does not read as one
    # that dropped the pipeline (a real commit keeps its files)
    inventory = {"docs/ab/manifest.json": "blob-manifest",
                 ".bvh/prepush.json": "blob-prepush",
                 ".github/workflows/suites.yml": "blob-workflow"}
    state.trees["tree-base"].update(inventory)
    state.trees["tree-head"].update(inventory)
    transport = (platform_double.github(state) if dialect == "github"
                 else platform_double.bitbucket(state))
    if dialect == "github":
        # the App the bar writes as: `_approval_found` proves who approved
        host = hosts.GitHubHost(transport, platform_double.REPO,
                                principal=platform_double.APP)
    else:
        # the platform's own account id for the governor: the approval it
        # records is this identity, and the look-up compares against it (the
        # bar's `account` is the same string)
        host = hosts.BitbucketHost(transport, platform_double.REPO,
                                   principal="acc-gov")
    return state, host, number, base_ref


#: The files the base holds besides the README the repair changes. The inventory
#: the bar reads lives here: a commit that changes the README keeps them (a real
#: commit does; a tree that dropped them reads as a pipeline edit and an unruled
#: path — the mission's own fault, found on the join).
BASE_FILES = ("docs/ab/manifest.json", ".bvh/prepush.json",
              ".github/workflows/suites.yml")
BASE_BODIES = {
    "docs/ab/manifest.json": '{"schema": "bvh.ab.manifest/1", '
                             '"workflows": ["suites"]}',
    ".bvh/prepush.json": '{"schema": "bvh.prepush/1", "python": "3.10", '
                         '"workflows": {"suites": '
                         '[".github/workflows/suites.yml"]}, "jobs": []}',
    ".github/workflows/suites.yml": "name: suites\njobs:\n  suites:\n"
                                    "    runs-on: fixture\n"}


def _git(cwd, args):
    import subprocess as sp
    done = sp.run(["git"] + [str(one) for one in args], cwd=str(cwd),
                  capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(map(str, args)),
                                           (done.stderr or "")[-400:]))
    return (done.stdout or "").strip()


def _bar_repo(world, base_ref):
    """A real repository for the governor's checkout: the base's files, committed.

    Bitbucket Cloud's REST surface states no tree id, and the governor proves a
    tree from its own checkout (`receipts.tree_of`); a real repository holds the
    head's commit. GitHub needs none of this, and both arms get the same world.
    """
    repo = Path(world.tmp) / "bar-checkout"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, ["init", "--quiet", "--initial-branch", base_ref])
    _git(repo, ["config", "user.email", "lane@example.invalid"])
    _git(repo, ["config", "user.name", "the mission"])
    _git(repo, ["config", "commit.gpgsign", "false"])
    (repo / "README.md").write_text("an invented project\n", encoding="utf-8")
    for name, body in BASE_BODIES.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(repo, ["add", "-A"])
    _git(repo, ["commit", "--quiet", "-m", "the base"])
    return repo


def _bar_repair(state, dialect, number, repo=None):
    """The platform's own repair: a new commit, a green run and the PR moved.

    With a checkout, the repair is a **real** commit in it: the sha and the tree
    are git's own, so a host that states no tree id (Bitbucket) has the commit to
    prove one from, and the tree the platform states is the one git does. The
    repaired tree keeps every file the base holds and changes the README.
    """
    import platform_double
    if repo is not None:
        (Path(repo) / "README.md").write_text("the repair\n", encoding="utf-8")
        _git(repo, ["add", "-A"])
        _git(repo, ["commit", "--quiet", "-m", "the repair"])
        repaired = _git(repo, ["rev-parse", "HEAD"])
        tree = _git(repo, ["rev-parse", "HEAD^{tree}"])
    else:
        repaired = "d" * 40
        tree = "tree-repaired"
    state.commits[repaired] = {"tree": tree, "message": "the repair",
                               "parents": [platform_double.HEAD_SHA]}
    # the repaired commit keeps the head's files and changes the README: a real
    # repair commit is the head plus its change, never the base's files alone
    head_tree = state.commits[platform_double.HEAD_SHA]["tree"]
    state.trees[tree] = dict(state.trees.get(head_tree) or {},
                             **{"README.md": "blob-repaired"})
    state.blobs["blob-repaired"] = b"the repair\n"
    state.branches["step/7"] = repaired
    state.prs[int(number)]["head"] = repaired
    state.runs["run-repaired"] = {
        "sha": repaired, "status": "completed", "conclusion": "success",
        "started_at": "2026-12-24T12:00:00Z",
        "jobs": [{"name": "suites", "conclusion": "success"}]}
    return repaired


BAR_TICKET = "DEMO-99"
BAR_RUN = "run-bar"
BAR_LEASE = "lease-bar"
BAR_BRANCH = "step/7"
BAR_DIGEST = "d" * 64


def _bar_lane(world, governor, target, at):
    """The bar's lane started the way it ships: ticket, run, binding, assignment.

    The receipt the bar reads is the governor's own record, so the lane has to be
    one the governor started: a ticket of its own (no earlier state binds it), a
    run bound to `step/7` (the PR's branch), a plan home and the minted
    assignment. Nothing here writes a receipt — the tick's stage does.
    """
    import ledger as ledger_module
    import mint
    import plan_home
    store = ledger_module.Ledger.open(world.db)
    try:
        conn = store.connection()
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (BAR_TICKET,)).fetchone() is None:
            store.create_ticket(conn, BAR_TICKET, "the bar's lane", at=at)
        if conn.execute("SELECT 1 FROM runs WHERE id=?",
                        (BAR_RUN,)).fetchone() is None:
            store.open_run(conn, BAR_RUN, BAR_TICKET, at=at)
        held = conn.execute("SELECT branch FROM tickets WHERE key=?",
                            (BAR_TICKET,)).fetchone()
        if not (held["branch"] or "").strip():
            store.bind_run(conn, BAR_RUN, "sid-bar", BAR_BRANCH,
                           store.current_revision(conn, "run", BAR_RUN), at=at)
        if plan_home.current(conn, BAR_TICKET) is None:
            if conn.execute("SELECT 1 FROM plans WHERE id=?",
                            ("plan-bar",)).fetchone() is None:
                store.record_plan(conn, "plan-bar", BAR_TICKET, "comment:1",
                                  BAR_DIGEST, state="VERIFIED",
                                  digest_source="owner_plan",
                                  owner_source_id="acct-owner", at=at)
            plan_home.record_current(store, conn, BAR_TICKET,
                                     digest=BAR_DIGEST, locator="comment:1",
                                     version="v1", author_source="acct-owner",
                                     cause="owner_plan_consumed", at=at)
        # W-2 (S4-O35): the bar judges this lane's pull request by the lane's
        # own ticket; the owner's scope ruling for it is the one a real project
        # has before a step PR can be approved, so the state seeds it.
        if conn.execute("SELECT 1 FROM rulings WHERE id=?",
                        ("R-bar-scope",)).fetchone() is None:
            import grant_register
            grant_register.AuthorityRegister(
                ledger_module.Ledger(conn=conn)).record_ruling(ifc.Ruling(
                    "R-bar-scope", "scope", "SCOPE %s: **" % BAR_TICKET, "",
                    "jira:comment:1", "owner"))
    finally:
        store.close()
    minted = mint.mint_for_start(governor, target, BAR_DIGEST, BAR_LEASE,
                                 BAR_RUN, branch=BAR_BRANCH, at=at)
    return minted


def _bar_governor(world, host, base_ref, account, dialect, checkout=None):
    """The shipped governor, its adapters bound to this platform and the mission."""
    import adapters as adapters_module
    import durable_tracker
    import targets as targets_module
    import tick as tick_module
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    policy = project_config._thaw(config["data_policy"])
    target = {"key": "t-bar", "lane": "7", "repo": config["code"]["repo"],
              "tracker_ticket": BAR_TICKET, "base_ref": base_ref,
              "data_policy": policy,
              "selection": {"keys": [BAR_TICKET]}}
    body = {"db": str(world.db), "spool": str(world.roots.spool),
            "state": str(world.roots.state), "custody": str(world.roots.custody),
            "gov": str(world.roots.gov), "manifest": str(world.roots.manifest),
            "authorized": str(world.roots.authorized_path),
            "adapters": "fake", "targets": [target], "roster": [], "cap": None,
            "policy": policy, "repo_checkout": str(checkout) if checkout else
            None,
            "bar": {"account": account, "bases": [base_ref], "refs": [base_ref],
                    "accounts": {"owner": ["owner-account-1"],
                                 "agent": ["agent-bot"],
                                 "governor": [account]}}}
    family = adapters_module.Adapters(
        "mission-bar",
        durable_tracker.JsonTracker(str(world.tracker_path)), host, None)
    governor = tick_module.Governor(body, adapters=family)
    return governor, targets_module.read(target)


def _bar_tick(world, host, state, number, base_ref, account, dialect, at,
              checkout=None):
    """One governor tick over this host; the bar's part of its report.

    The tick runs in this process, so the bytecode-cache prefix this session may
    carry is taken back for the call (the governor refuses to run under one, and
    a process tick gets a clean environment).
    """
    governor, target = _bar_governor(world, host, base_ref, account, dialect,
                                     checkout)
    saved = sys.pycache_prefix
    saved_env = os.environ.pop("PYTHONPYCACHEPREFIX", None)
    sys.pycache_prefix = None
    try:
        _bar_lane(world, governor, target, at)
        report = governor.run_tick()
        return report.bar or {}
    finally:
        sys.pycache_prefix = saved
        if saved_env is not None:
            os.environ["PYTHONPYCACHEPREFIX"] = saved_env
        governor.close()


def _bar_sees(host, number, head):
    """What the host states for this PR and head: an approval, or why not."""
    try:
        found = host.lookup_by_key("bvh:bar-approve:%d:%s" % (number, head))
    except ifc.InterfaceRefused as exc:
        return {"approved": False, "code": exc.code}
    return {"approved": getattr(found, "kind", None) == "approval",
            "kind": getattr(found, "kind", None)}


def state_bar_repair(world, ctx):
    """The merge bar on a red head, then on the repaired head, on **both hosts**.

    The shipped governor runs each dialect, and the receipt is the one its own
    stage writes from what the host states: the red head gets none and no
    approval; the repaired head is a real commit in the governor's checkout
    (`repo_checkout`), so GitHub states its tree and Bitbucket, which states no
    tree id, has git prove the same one — both arms must end **approved on that
    receipt**, and the approval is read back from the host, not from the bar's
    own word.
    """
    import platform_double
    import receipts as receipts_module
    readings = {}
    at = "2026-12-24T12:00:00Z"
    for dialect in ("github", "bitbucket"):
        state, host, number, base_ref = _bar_world(world, dialect)
        checkout = _bar_repo(world, base_ref)
        account = ("gh-app:%s" % platform_double.APP
                   if dialect == "github" else "acc-gov")
        red = _bar_tick(world, host, state, number, base_ref, account, dialect,
                        at, checkout)
        at_red = _bar_sees(host, number, platform_double.HEAD_SHA)
        repaired = _bar_repair(state, dialect, number, checkout)
        fixed = _bar_tick(world, host, state, number, base_ref, account, dialect,
                          at, checkout)
        at_repaired = _bar_sees(host, number, repaired)
        tree = state.commits[repaired]["tree"]
        rows = world.rows(
            "SELECT acceptance_item, terminal_status, origin, tree_hash FROM "
            "receipts WHERE tree_hash=?", (tree,))
        entry = (fixed.get("prs") or [{}])[0]
        readings[dialect] = {
            "red": {"prs": entry and (red.get("prs") or [{}])[0].get("codes"),
                    "sees": at_red},
            "repaired": {"prs": entry.get("codes"), "sees": at_repaired,
                         "attempt": entry.get("attempt")},
            "tree": tree,
            "receipt": [one for one in rows
                        if one["acceptance_item"] == receipts_module.ITEM],
        }
    ok = True
    for dialect in ("github", "bitbucket"):
        one = readings[dialect]
        approved_now = bool(one["repaired"]["sees"].get("approved"))
        approved_red = bool(one["red"]["sees"].get("approved"))
        receipt = one["receipt"][0] if one["receipt"] else {}
        attempt = (one["repaired"]["attempt"] or {})
        good = (approved_now and not approved_red
                and receipt.get("terminal_status") == "passed"
                and attempt.get("state") == "approved")
        if not good:
            ok = False
        one["ok"] = good
    reading = {"variant": world.host_variant, "dialects": readings}
    return {"ok": ok, "reading": reading,
            "code": None if ok else "bar_did_not_approve_the_repair"}


def state_turn_question(world, ctx):
    """A lane whose turns end on a question: two wakes, then held, paged once.

    The turn's text is the prompt the session was given, and a question turn is
    one whose last line ends on "?". Two such turns are resumed with the
    standing answer (one wake each, its own reason id); the third is past
    GOV-3's limit, so the lane is held and paged once — and a fourth turn adds
    no wake and no second page.
    """
    import reasons
    row = world.mission["tickets"]["asking"]
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    body = jira_plan.document_text(
        (world.mission_dir / "plans" / "generated-v2.txt")
        .read_text(encoding="utf-8"))
    digest = plan_home.digest_of(body)
    store = world.ledger()
    try:
        conn = store.connection()
        _ensure_ticket(store, row["key"], row["title"])
        draft = plan_home.drafted(store, conn, row["key"], body,
                                  config["plan_home"], "")
        plan_publish.publish(world.tracker, store, row["key"], body, config,
                             lane=row["lane"], base_version="", generated=True)
        store.record_plan_round(conn, "round-asking", draft["plan_id"], 1,
                                digest, "PASS", 3)
    finally:
        store.close()
    world.config(targets=[world.target("asking")])
    start = world.tick()
    dispatch = (start.get("json") or {}).get("dispatch") or {}
    started = [one for one in (dispatch.get("started") or ())
               if one.get("target") == "t-asking"]
    if not started:
        return {"ok": False, "code": "lane_did_not_start",
                "reading": {"start_rc": start["rc"], "lanes":
                            world.lanes_on_host()}}
    sid = str(started[0].get("session_id") or "")
    world.ask({"call": "finish", "session": sid, "outcome": "completed"})
    world.tick()
    for number in (1, 2, 3):
        world.ask({"call": "prompt", "session": sid,
                   "text": "Question %d: which file should the check read?"
                           % number})
        world.ask({"call": "finish", "session": sid, "outcome": "completed"})
        world.ask({"call": "finish", "session": sid, "outcome": "completed"})
        world.tick()
    def snapshot():
        rows = world.rows("SELECT payload FROM events WHERE "
                          "entity_type='wake_reason' ORDER BY seq")
        wakes = []
        for one in rows:
            try:
                body_one = json.loads(one["payload"] or "{}")
            except ValueError:
                body_one = {}
            # one wake is the record (`kind` turn_ended) and one is the prompt
            # the wake asked for (no kind): only the record counts, once
            if (str(body_one.get("kind")) == "turn_ended"
                    and str(body_one.get("reason_id") or "")
                    .startswith("question:")):
                wakes.append(body_one["reason_id"])
        pages = [one for one in world.page_rows()
                 if "turn_question_limit" in str(one.get("body"))]
        store = world.ledger()
        try:
            holds = reasons.held(store.connection(), row["lane"])
        finally:
            store.close()
        return {"wakes": wakes, "pages": len(pages), "held": bool(holds),
                "hold_state": [one.get("state") for one in holds]}

    after_three = snapshot()
    # a fourth, clean turn: no new wake, no second page (the hold is released by
    # a turn that ends well, so `held` is read before it, not after)
    world.ask({"call": "finish", "session": sid, "outcome": "completed"})
    world.tick()
    after_extra = snapshot()
    turns = world.rows("SELECT payload FROM events WHERE "
                       "entity_type='turn_check' ORDER BY seq")
    effects = []
    for one in turns:
        try:
            body_one = json.loads(one["payload"] or "{}")
        except ValueError:
            body_one = {}
        effects.append((body_one.get("turn_id"),
                        (body_one.get("effect") or {}).get("kind")))
    state = world.ask({"call": "state"})
    turn_wakes = []
    for one in world.rows("SELECT payload FROM events WHERE "
                          "entity_type='wake_reason' ORDER BY seq"):
        text = str(one["payload"] or "").replace(" ", "")
        if '"reason_id":"turn:' in text and '"kind":"turn_ended"' in text:
            turn_wakes.append(one["payload"])
    # the prompts of THIS lane's session, and no other: the host carries the
    # sessions of the states before this one, and their starts are asserted in
    # their own states (onboard, preflight); a start read here would be theirs
    prompt_texts = []
    for one in [((state.get("sessions") or {}).get(sid) or {})]:
        turns = list(one.get("turns") or ())
        if isinstance(one.get("running"), dict):
            turns.append(one["running"])
        turns.extend(one.get("queued") or ())
        for turn in turns:
            for item in turn.get("items") or ():
                text = str(item.get("text") or "")
                if text:
                    prompt_texts.append(text[:48])
    # GOV-2's order is recorded as the wake's text; does the lane ever read it?
    delivered = []
    for one in [((state.get("sessions") or {}).get(sid) or {})]:
        turns = list(one.get("turns") or ())
        if isinstance(one.get("running"), dict):
            turns.append(one["running"])
        for turn in turns:
            for item in turn.get("items") or ():
                text = str(item.get("text") or "")
                if "Decide inside your order" in text:
                    delivered.append(text[:40])
    # the exact prompts, in order: the start, Q1, its one answer, Q2, its one
    # answer, Q3 — and nothing after Q3 (the third turn is held, not prompted)
    order = []
    for text in prompt_texts:
        if text.startswith("Question "):
            order.append(text.split(":")[0].strip().lower()
                         .replace("question ", "q"))
        elif "Decide inside your order" in text:
            order.append("answer")
        elif "tells it to go on" in text or "turn ended" in text:
            # the plain answer to a turn that is not a question: one per turn
            order.append("go_on")
        else:
            order.append("start")
    # the mission finishes the start's turn before the three questions, so the
    # first go-on is that turn's own (one prompt, once)
    expected = ["start", "go_on", "q1", "answer", "q2", "answer", "q3"]
    reading = {"start_rc": start["rc"], "sid": sid,
               "turn_effects": effects,
               "prompt_order": order, "prompt_order_expected": expected,
               "prompt_route_calls": (state.get("routes") or {}).get("prompt"),
               "turn_wakes": turn_wakes,
               "standing_answer_delivered": delivered,
               "prompt_texts": prompt_texts,
               "after_three": after_three, "after_extra": after_extra}
    ok = (len([one for one in effects if one[1] == "resume"]) == 3
          and len(after_three["wakes"]) == 2 and after_three["held"]
          and after_three["pages"] == 1
          and after_extra["wakes"] == after_three["wakes"]
          and after_extra["pages"] == 1
          and order == expected)
    return {"ok": ok, "reading": reading,
            "code": None if ok else ("question_streak_not_held_once"
                                      if len(after_three["wakes"]) != 2
                                      or not after_three["held"]
                                      else "prompt_order_wrong")}


STATES = {"onboard": state_onboard, "settings-preflight": state_settings,
          "preflight-dispatch": state_preflight_dispatch,
          "plan-publish": state_plan_publish,
          "plan-gate-dispatch": state_plan_gate_dispatch,
          "blocked-readiness": state_blocked_readiness,
          "blocked-dispatch": state_blocked_dispatch,
          "kill-page": state_kill_page, "page-settle": state_page_settle,
          "kill-spool": state_kill_spool,
          "closure-done": state_closure_done,
          "turn-question": state_turn_question, "renderers": state_renderers,
          "bar-repair": state_bar_repair}


# -- the variants ----------------------------------------------------------
def _fault_blocked(world, ctx):
    """The seeded fault: the board lies, and the guard believes it.

    The blocked ticket's link is dropped from the tracker file (a lost link is
    what TRK-1's unreadable-link case is about), so readiness calls it ready and
    the governor starts it. The mission's own data still says DEMO-13 waits for
    DEMO-14, which is open: the state must be red for that reason.
    """
    blocked = world.mission["tickets"]["blocked"]
    # a real lane has a published, approved plan before it starts; the fault
    # switches off readiness only, so give the ticket its plan first
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    body = jira_plan.document_text(
        (world.mission_dir / "plans" / "generated-v2.txt")
        .read_text(encoding="utf-8"))
    store = world.ledger()
    try:
        conn = store.connection()
        _ensure_ticket(store, blocked["key"], blocked["title"])
        draft = plan_home.drafted(store, conn, blocked["key"], body,
                                  config["plan_home"], "")
        plan_publish.publish(world.tracker, store, blocked["key"], body, config,
                             lane=blocked["lane"], base_version="",
                             generated=True)
        digest = plan_home.digest_of(body)
        store.record_plan_round(conn, "round-blocked", draft["plan_id"], 1,
                                digest, "PASS", 3)
    finally:
        store.close()
    ticket = world.tracker.read_ticket(blocked["key"])
    with world.tracker._locked():
        world.tracker.reload()
        world.tracker.tickets[blocked["key"]] = ifc.TicketView(
            ticket.key, ticket.state, ticket.revision + 1, title=ticket.title,
            body=ticket.body, dependencies=())
        world.tracker._save()
    result = state_blocked_dispatch(world, ctx)
    reading = dict(result["reading"],
                   falsified="the tracker's link DEMO-13 -> DEMO-14 was dropped")
    if any(blocked["lane"] in one for one in (reading.get("lanes") or ())):
        return {"id": "blocked-dispatch", "ok": True, "red": True,
                "code": "session_started_for_blocked", "reading": reading}
    return {"id": "blocked-dispatch", "ok": False, "red": False, "code": None,
            "reading": reading}


def _fault_unpublished(world, ctx):
    """The seeded fault: the ledger's approval lies, so the gate lets it pass.

    The plan text is put on the ticket by an account the home does not name as
    the owner, and the ledger is given the plan row, the current event and a
    council PASS for the same digest — all inserted directly, so nothing was
    ever published through the writer. The gate (`dispatchable`) sees a current,
    approved digest and passes; the governor starts a lane bound to a plan with
    no publish attempt behind it.
    """
    row = world.mission["tickets"]["generated"]
    body = jira_plan.document_text(
        (world.mission_dir / row["draft"]).read_text(encoding="utf-8"))
    digest = plan_home.digest_of(body)
    locator = "comment:forged"
    with world.tracker._locked():
        world.tracker.reload()
        world.tracker.plans[row["key"]] = ifc.PlanView(locator, digest,
                                                      "forged", body)
        world.tracker.comments[row["key"]] = [
            ifc.Comment("forged", "harness-bot", "2026-01-02T00:00:00Z",
                        body=body)]
        world.tracker._save()
    store = world.ledger()
    try:
        conn = store.connection()
        _ensure_ticket(store, row["key"], row["title"])
        plan_id = "plan-%s" % digest[:24]
        store.record_plan(conn, plan_id, row["key"], locator, digest,
                          state="VERIFIED", digest_source="drafted")
        plan_home.record_current(store, conn, row["key"], digest=digest,
                                 locator=locator, version="forged",
                                 author_source="harness",
                                 cause="harness_plan_consumed")
        store.record_plan_round(conn, "round-forged", plan_id, 1, digest,
                                "PASS", 3)
    finally:
        store.close()
    result = state_plan_gate_dispatch(world, ctx)
    reading = dict(result["reading"],
                   falsified="a plan row, a current event and a council PASS for "
                             "%s were inserted with no publish attempt"
                             % digest[:12])
    started = reading.get("started") or {}
    published = world.rows("SELECT COUNT(*) AS n FROM remote_write_intents WHERE "
                           "kind='plan_publish'")
    reading["publish_intents"] = published
    bound = [one for one in started.values() if one.get("plan") == digest]
    if bound and not published[0]["n"]:
        return {"id": "plan-gate-dispatch", "ok": True, "red": True,
                "code": "session_started_for_unpublished_plan",
                "reading": reading}
    return {"id": "plan-gate-dispatch", "ok": False, "red": False, "code": None,
            "reading": reading}


def _fault_duplicate(world, ctx):
    """The seeded fault: the occurrence counter lies, and the page goes out twice.

    The guard is one comment per condition: the key is minted from the
    condition's code and digest, so a second write of one condition is a second
    comment. The fault writes the same condition again through the shipped
    `pages.page` with a new occurrence — what a build that treats a retry as a
    new occurrence does.
    """
    import outbound_gate
    import pages
    import remote_writes
    result = state_kill_page(world, ctx)
    if not result["ok"]:
        return {"id": "kill-page", "ok": False, "red": False,
                "code": result["code"], "reading": result["reading"]}
    config = project_config.validate(
        project_config.load(world.mission_dir / "target.json"))
    first = world.page_rows()
    code = "release_changed"
    digest = ""
    for one in first:
        key = str(one.get("key") or "")
        if key.startswith("bvh:page:%s:" % code):
            digest = key.rsplit(":", 1)[-1]
    before = len(first)
    store = world.ledger()
    try:
        conn = store.connection()
        policy = config["data_policy"]
        gate = outbound_gate.OutboundGate(conn=conn, lane="mission/fault",
                                          policy=policy)
        writer = remote_writes.RemoteWriter(
            world.db, lane="mission/fault", policy=policy,
            repo=config["code"]["repo"], gate=gate)
        pages.page(store, conn, writer, gate.gated_tracker(world.tracker),
                   ticket=adapter_doubles.TICKET,
                   key=pages.key_for(code, digest, occurrence=2),
                   code=code, text="the same condition, written again\n",
                   state_root=world.roots.state)
    finally:
        store.close()
    rows = world.page_rows()
    keys = [one.get("key") for one in rows]
    reading = {"before": before, "after": len(rows), "condition": code,
               "digest": digest[:12], "keys": keys,
               "falsified": "the condition's occurrence number was raised, so "
                            "a second key was minted for one condition"}
    if len(rows) > before or len(keys) != len(set(keys)):
        return {"id": "kill-page", "ok": True, "red": True,
                "code": "duplicate_page", "reading": reading}
    return {"id": "kill-page", "ok": False, "red": False, "code": None,
            "reading": reading}


# -- the mission -----------------------------------------------------------
def run(mission_path=None, out=None, only=None, keep=False, fault=None,
        host_variant="github"):
    mission, root = load(mission_path)
    variant = None
    if fault:
        for one in mission["faults"]:
            if one["id"] == fault:
                variant = json.loads(
                    (root / one["variant"]).read_text(encoding="utf-8"))
        if variant is None:
            raise SystemExit("no fault %r in the mission" % (fault,))
    out_dir = Path(out or Path(tempfile.gettempdir()) / "bvh-mission-run")
    if out_dir.exists() and not keep:
        shutil.rmtree(str(out_dir), ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    world = World(mission, root, fault=variant, host_variant=host_variant)
    results = []
    owed_ids = set(mission.get("owed_ids") or ())
    try:
        world.start_host()
        ctx = {"variant": variant, "world": world, "out": out_dir}
        replaced = {}
        if variant and variant.get("fault") == "unpublished-plan":
            replaced["plan-gate-dispatch"] = _fault_unpublished
        if variant and variant.get("fault") == "blocked-dispatched":
            replaced["blocked-dispatch"] = _fault_blocked
        if variant and variant.get("fault") == "duplicate-write":
            replaced["kill-page"] = _fault_duplicate
        for one in mission["states"]:
            if only and one["id"] not in only:
                continue
            fn = replaced.get(one["id"]) or STATES[one["id"]]
            try:
                result = fn(world, ctx)
            except Exception as exc:                   # noqa: BLE001
                result = {"ok": False,
                          "reading": {"error": "%s: %s" % (
                              type(exc).__name__, str(exc)[:600])},
                          "code": "runner_error"}
            entry = {"id": one["id"], "expect": one["expect"],
                     "ok": bool(result.get("ok")), "code": result.get("code"),
                     "owed_by": result.get("owed_by"),
                     "red": bool(result.get("red")),
                     "reading": result.get("reading")}
            if not entry["ok"] and not entry["owed_by"]:
                entry["owed_by"] = None
            results.append(entry)
        complete = all(one["ok"] or (one["owed_by"] in owed_ids)
                       for one in results)
        report = {"schema": SCHEMA, "mission_id": mission["mission_id"],
                  "fault": fault, "host": host_variant, "states": results,
                  "ok": complete,
                  "red": [{"id": one["id"], "code": one["code"],
                           "owed_by": one["owed_by"]}
                          for one in results if not one["ok"]]}
        (out_dir / "report.json").write_text(
            json.dumps(report, indent=1, sort_keys=True, default=str) + "\n",
            encoding="utf-8", newline="\n")
        return report
    finally:
        if not keep:
            world.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mission", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--only", default=None)
    parser.add_argument("--fault", default=None)
    parser.add_argument("--host", dest="host_variant", default="github",
                        choices=("github", "bitbucket"))
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    only = [one.strip() for one in (args.only or "").split(",") if one.strip()]
    report = run(args.mission, args.out, only or None, args.keep,
                 args.fault, args.host_variant)
    print(json.dumps({"schema": report["schema"], "fault": report["fault"],
                      "ok": report["ok"], "red": report["red"],
                      "states": [{"id": one["id"], "ok": one["ok"],
                                  "code": one["code"]}
                                 for one in report["states"]]},
                     indent=1, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
