#!/usr/bin/env python3
"""scenario_machine — random honest and hostile sequences over the shipped Governor.

One machine, many sequences, one fixed seed: the governor started the way it
ships (`tick.Governor(config)`, the `fake` adapter family, the default clock, a
real store), and actions drawn from the table below. After every step the
invariants are checked; a failure prints the shortest sequence that reaches it,
so a fault is reported as the fewest actions that show it.

The strict fake host is S7a-A's (step 2). Until its seam says `strict fake ready
at <sha>`, this machine runs on the host of the merged branch, and the two lines
that build it are the only place to swap (`_host`).

Stdlib only, Python 3.10.
"""
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import tick  # noqa: E402

TICKET = adapter_doubles.TICKET
KILL_POINTS = ("lease", "slot", "create", "row", "rename", "bindrun",
               "record", "publish")
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


class Killed(BaseException):
    """The injected process death: a BaseException, as a real kill is."""

    def __init__(self, point):
        self.point = point
        super().__init__("killed at %s" % point)


class World:
    """One temporary governor root, its store and its fake host, across restarts."""

    def __init__(self, roots=None):
        # this workstation starts Python with a bytecode cache prefix; the
        # machine's process takes it back so a tick can run (the guard's test
        # sets it again)
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.roots = roots or gov_kit.Roots()
        self.conn = self.roots.migrated_store()
        self.family = None
        self.governor = None
        self.ended = Path(self.roots.state) / "ended"
        self.honest_ticks = 0
        self._install_seats()

    # -- the seams the machine knocks on --------------------------------
    @staticmethod
    def _install_seats():
        import gov
        gov.register("seats", lambda target, models=None: {
            "ok": True, "model": (models or ["fake/one"])[0],
            "state": "passed", "reason": "the machine's seat"})

    def count_tick(self):
        self.honest_ticks += 1

    def start(self):
        """One process's life: the shipped start-up path, the fake family."""
        import gov
        if self.governor is not None:
            return self.governor
        body = self.roots.config(roster=["fake/one", "fake/two"])
        self.governor = tick.Governor(body)
        return self.governor

    def stop(self, killed=False):
        if self.governor is not None:
            try:
                self.governor.close()
            except Exception:
                pass
            self.governor = None

    def close(self):
        self.stop()
        try:
            self.conn.close()
        finally:
            self.roots.close()
            sys.pycache_prefix = self.saved_prefix

    # -- the host's knobs ----------------------------------------------
    def host(self):
        return None if self.governor is None else self.governor.host.fake

    def slots(self):
        return self.conn.execute("SELECT id, lane, session_id, lease_id, state "
                                 "FROM slot_leases WHERE state='held'").fetchall()

    def leases(self):
        return self.conn.execute("SELECT * FROM leases WHERE state='held'"
                                 ).fetchall()

    def sessions(self):
        return self.conn.execute("SELECT sid, lane, state FROM sessions"
                                 ).fetchall()

    def comments(self):
        if self.governor is None:
            return []
        return self.governor._raw_tracker.comments.get(TICKET, [])

    def pages(self):
        import pages
        return pages.spilled(str(self.roots.state))[0]

    # -- the invariants -------------------------------------------------
    def faults(self):
        out = []
        host = self.host()
        live = list(host.sessions) if host is not None else []
        by_lane = {}
        for row in self.leases():
            if row["kind"] == "session":
                by_lane.setdefault(str(row["scope"]).split("/")[0], []).append(row)
        slots = self.slots()
        lanes = {str(one["scope"]).split("/")[0] for one in self.leases()
                 if one["kind"] == "session"}
        for lane in lanes:
            if len(by_lane.get(lane, [])) > 1:
                out.append(("one lease per lane", lane,
                            [one["scope"] for one in by_lane[lane]]))
        per_session = {}
        for slot in slots:
            per_session.setdefault(slot["session_id"], []).append(slot["id"])
        for session, ids in per_session.items():
            if len(ids) > 1:
                out.append(("one slot per session", session, ids))
        if live and len(set(live)) > len({one["lane"] for one in self.sessions()}):
            out.append(("one session per lane", live, None))
        # an ended session is never prompted again (N7)
        ended = [row["sid"] for row in self.conn.execute(
            "SELECT sid FROM sessions WHERE state IN ('closed', 'missing')")]
        prompts = {}
        for row in self.conn.execute("SELECT sid, state FROM sessions"):
            prompts[row["sid"]] = row["state"]
        if self.governor is not None:
            for sid, state in prompts.items():
                if state in ("closed", "missing") and sid in live:
                    out.append(("an ended session is live on the host", sid,
                                state))
        # no lease and no slot without a live session or an open intent
        intents = []
        for row in self.conn.execute("SELECT payload FROM events WHERE "
                                     "entity_type='start_intent'"):
            try:
                intents.append(json.loads(row["payload"]))
            except ValueError:
                continue
        open_lanes = {one.get("lane") for one in intents
                      if one.get("state") == "open"}
        if self.honest_ticks >= 2 and not open_lanes:
            busy_sessions = {one["session_id"] for one in slots}
            for lease in self.leases():
                if lease["kind"] == "session" and not any(
                        one["lease_id"] == lease["id"] for one in slots):
                    out.append(("a session lease with no slot", lease["id"],
                                lease["scope"]))
            for slot in slots:
                if slot["session_id"] not in busy_sessions:
                    continue
        for slot in slots:
            if live and slot["session_id"] not in live:
                intents = [row for row in self.conn.execute(
                    "SELECT payload FROM events WHERE entity_type="
                    "'start_intent'")]
                open_intents = [json.loads(row["payload"]) for row in intents
                                if json.loads(row["payload"]).get("state")
                                == "open"]
                if not open_intents:
                    out.append(("a slot with no live session", slot["session_id"],
                                [one["slot_key"] for one in open_intents]))
        return out


def _kill_at(world, point):
    """Inject one process death at a named point of the tick (an exception)."""
    original = {}

    def wrap(name, module, attr):
        original[name] = getattr(module, attr)
        call = original[name]

        def patched(*args, **kwargs):
            if not kwargs.pop("_machine_ok", False):
                raise Killed(point)
            return call(*args, **kwargs)
        setattr(module, attr, patched)

    def one_tick():
        raise Killed(point)

    if point == "lease":
        governor = world.governor
        real = governor.leases().acquire
        governor.leases().acquire = lambda *a, **k: (_ for _ in ()).throw(
            Killed(point))
        return lambda: setattr(governor.leases(), "acquire", real)
    if point == "slot":
        raise Killed(point)
    if point == "publish":
        real = world.governor._publish
        world.governor._publish = lambda *a, **k: (_ for _ in ()).throw(
            Killed(point))
        return lambda: setattr(world.governor, "_publish", real)
    if point == "record":
        real = world.governor._record
        world.governor._record = lambda *a, **k: (_ for _ in ()).throw(
            Killed(point))
        return lambda: setattr(world.governor, "_record", real)
    if point in ("create", "row", "rename", "bindrun"):
        host = world.governor.host
        attr = {"create": "create", "row": "_write_row",
                "rename": "_take", "bindrun": None}[point]
        if attr is None:
            real = dispatch._bind_run
            dispatch._bind_run = lambda *a, **k: (_ for _ in ()).throw(
                Killed(point))
            return lambda: setattr(dispatch, "_bind_run", real)
        real = getattr(host, attr)
        setattr(host, attr, lambda *a, **k: (_ for _ in ()).throw(Killed(point)))
        return lambda: setattr(host, attr, real)
    raise Killed(point)


def _marker(world, kind="good"):
    world.ended.mkdir(parents=True, exist_ok=True)
    sid = "sess-%s" % kind
    folder = world.roots.tmp / sid
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "wire.jsonl"
    log.write_text(LOG, encoding="utf-8")
    trace = folder / "trace.db"
    import state_schema
    state_schema.open_trace(trace, create=True).close()
    world.conn.execute("INSERT OR IGNORE INTO sessions(sid, name, state) "
                       "VALUES(?, ?, 'active')", (sid, ">> s7a/lane-a"))
    world.conn.commit()
    body = json.dumps({"sid": sid, "log": str(log), "trace": str(trace)})
    path = world.ended / ("%s.json" % sid)
    if kind == "half":
        body = body[:len(body) // 2]
    path.write_text(body, encoding="utf-8")
    return path


def actions():
    """(name, callable) pairs: the honest ones and the hostile ones."""
    def tick_once(world):
        world.governor.run_tick()

    def kill(world, point):
        undo = None
        try:
            try:
                undo = _kill_at(world, point)
                world.governor.run_tick()
            except Killed:
                pass
        finally:
            if callable(undo):
                undo()
        world.stop()
        world.start()

    def lost(world, before=False):
        world.host().lose_create_reply = True
        try:
            world.governor.run_tick()
        except Exception:
            pass

    def late(world):
        world.host().delay_listings = 6
        world.governor.run_tick()

    def gone(world):
        host = world.host()
        for sid in list(host.sessions):
            host.sessions.pop(sid, None)

    def down(world):
        world.host().outage = True

    def up(world):
        world.host().outage = False

    def marker(world, kind="good"):
        _marker(world, kind)

    def done_ticket(world):
        world.conn.execute("INSERT OR IGNORE INTO tickets(key, title, state, "
                           "revision, opened_at, updated_at) VALUES(?, ?, "
                           "'DONE', 0, '', '')", (TICKET, "the ticket"))
        world.conn.commit()

    def cap(world):
        world.roots.cap_override = True
        world.governor.meter().record_reading(
            dict(gov_kit.reading(), free_bytes=1, provider_in_flight=0,
                 provider_input_tokens=0), at=world.governor.now())

    def watch(world):
        import gov
        gov.register("after_tick", lambda report: {"state": "watch fired"})

    return {
        "tick": lambda world: tick_once(world),
        "kill": lambda world, point="create": kill(world, point),
        "lost": lambda world: lost(world),
        "late": lambda world: late(world),
        "gone": lambda world: gone(world),
        "down": lambda world: down(world),
        "up": lambda world: up(world),
        "marker": lambda world, kind="good": marker(world, kind),
        "done": lambda world: done_ticket(world),
        "cap": lambda world: cap(world),
        "watch": lambda world: watch(world),
    }


def run_sequence(world, sequence, actions_map):
    """Run the steps, checking the invariants after each; return the first fault."""
    for index, (name, kwargs) in enumerate(sequence):
        try:
            actions_map[name](world, **kwargs)
        except Killed:
            pass
        except BaseException as exc:            # noqa: BLE001 - a step's fault
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return {"at": index, "step": (name, kwargs), "invariant": "untyped",
                    "detail": "%s: %s" % (type(exc).__name__, exc)}
        if name == "tick":
            world.count_tick()
        faults = world.faults()
        if faults:
            return {"at": index, "step": (name, kwargs),
                    "invariant": faults[0][0], "detail": faults[0][1]}
    return None


def shrink(world_factory, sequence, actions_map, failing):
    """Drop steps while the fault stays: the shortest sequence that shows it."""
    best = list(sequence[:failing["at"] + 1])
    changed = True
    while changed:
        changed = False
        for index in range(len(best)):
            candidate = best[:index] + best[index + 1:]
            world = world_factory()
            try:
                world.start()
                fault = run_sequence(world, candidate, actions_map)
            finally:
                world.close()
            if fault is not None and fault["invariant"] == failing["invariant"]:
                best = candidate
                changed = True
                break
    return best
