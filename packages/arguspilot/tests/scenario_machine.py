#!/usr/bin/env python3
"""scenario_machine — random honest and hostile sequences over the shipped Governor.

One machine, many sequences, one fixed seed: the governor started the way it
ships (`tick.Governor(config)`, the default clock, a real store), with the strict
fake host reached **in this process** (`gov_host.InProcessHost`, the same object
`fake_host.FakeHost` serves over a socket) and the tracker and code host of the
repository's doubles. The host and the two doubles live as long as the world, so
a governor restarted inside one sequence finds the same sessions, queues, tickets
and branches — which is what a real restart leaves behind.

Actions are drawn from the table below; a kill is an injected death at a named
point of the tick (a `BaseException`, as a real kill is: the governor's own
handlers do not catch it and the state it wrote stays). After every step the
invariants are checked; a failure prints the shortest sequence that reaches it.

Stdlib only, Python 3.10.
"""
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402

import adapter_doubles  # noqa: E402
import adapters  # noqa: E402
import caps  # noqa: E402
import dispatch  # noqa: E402
import gov_host  # noqa: E402
import host_instances  # noqa: E402
import session_host  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"
KILL_POINTS = ("lease", "slot", "create", "row", "rename", "bindrun",
               "record", "publish")
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


class Killed(BaseException):
    """The injected process death: a BaseException, as a real kill is."""

    def __init__(self, point):
        self.point = point
        super().__init__("killed at %s" % point)


class _Instance:
    """The host instance file the adapter reads: always the live host's."""

    def __init__(self, host):
        self.host = host

    def read(self):
        return host_instances.Instance(
            server_id=self.host.server_id, host="127.0.0.1", port=1,
            pid=os.getpid(), token=self.host.token,
            host_version=self.host.host_version, started_at=0.0,
            path="<memory>")

    def alive(self, one):
        return True


class World:
    """One temporary governor root, its store, its host and its doubles."""

    def __init__(self, roots=None):
        # this workstation starts Python with a bytecode cache prefix; the
        # machine's process takes it back so a tick can run (the guard's test
        # sets it again)
        self.saved_prefix = sys.pycache_prefix
        self.saved_cache_env = os.environ.get("PYTHONPYCACHEPREFIX")
        sys.pycache_prefix = None
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.roots = roots or gov_kit.Roots()
        self.conn = self.roots.migrated_store()
        # a start makes a real worktree under `paths.get("wt")`; the world keeps
        # that under its own root, never the workstation's
        self.saved_wt = os.environ.get("BVH_PATH_WT")
        self.wt = self.roots.tmp / "wt"
        self.wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(self.wt)
        self.host = gov_host.build()
        self.tracker = adapter_doubles.StrictTracker()
        self.code_host = adapter_doubles.StrictCodeHost()
        self.governor = None
        self.ended = Path(self.roots.state) / "ended"
        self.honest = 0
        self.hostile = 0
        self.refusals = []
        self.watched = []
        # what really happened, for the run's own guard (S7b-1): a run where
        # nothing starts must not pass just because no invariant can fire
        self.counts = {"lanes_started": 0, "prompts_landed": 0,
                       "write_kills": 0}
        self._seen = {"creates": 0, "prompts": 0}
        # the seat is S7a-C's real module, judged against a real lock and real
        # readings the machine can put out of step (Y5)
        self.legs = ["fake/one"]
        self.lock_file = self.roots.tmp / "versions.lock.json"
        self.lock_file.write_text(json.dumps(LOCK), encoding="utf-8")
        self.readings = {name: {"version": entry["version"], "sha256": None}
                         for name, entry in LOCK["components"].items()}
        self._observe()

    # -- the seams the machine knocks on --------------------------------
    LOCK_PATCH = None

    def _observe(self):
        """The observers' readings, injected: a measurement the machine owns."""
        import preflight
        if World.LOCK_PATCH is None:
            World.LOCK_PATCH = preflight.observe_all
        preflight.observe_all = lambda environ=None: dict(self.readings)

    def _install_seats(self, governor):
        """The real seat module, a table built from the machine's legs (Y5)."""
        import gov
        import seats

        def hook(target, *, models=None, lock=None, observed=None):
            table = seats.Table.from_config({"seats": {"orchestrator": {
                "model_scoped": True,
                "routes": [{"model": one} for one in self.legs]}}})
            return seats.verdict_for(table, governor=governor)(
                target, models=models, lock=lock, observed=observed)

        gov.register("seats", hook)
        return hook

    def start(self):
        """One process's life: the shipped start-up path, this world's host."""
        if self.governor is not None:
            return self.governor
        adapter = session_host.SessionHost(
            _Instance(self.host), transport=self.host.transport(),
            conn=None, slots=None, wait=lambda seconds: None)
        self.adapter = adapter
        family = adapters.Adapters("fake", self.tracker, self.code_host,
                                   adapter)
        # every lane starts in its own folder: the fixture's real clone, and the
        # doubled host answers the commit it holds
        checkout, base_sha = self.roots.checkout()
        adapters._point_fake_host(self.code_host, checkout)
        body = self.roots.config(roster=["fake/one", "fake/two"],
                                 lock=str(self.lock_file),
                                 repo_checkout=checkout)
        # the fixture states its platform's settings truthfully: the project's
        # own words, all present (the kit's one place for it)
        gov_kit.GovCase._settings_present(self.tracker, body.get("project"),
                                          self.code_host)
        self.governor = tick.Governor(body, adapters=family)
        # the plan gate: the kit's owner plan for every target's ticket
        class _Kit(object):
            conn = self.conn

        gov_kit.GovCase.seed_plans(_Kit(), self.governor, body)
        self._install_seats(self.governor)
        return self.governor

    def stop(self):
        if self.governor is not None:
            try:
                self.governor.close()
            except Exception:
                pass
            self.governor = None
        # the next process's start-up puts its own connection on the adapter
        adapter = getattr(self, "adapter", None)
        if adapter is not None:
            adapter.conn = None

    def close(self):
        self.stop()
        if World.LOCK_PATCH is not None:
            import preflight
            preflight.observe_all = World.LOCK_PATCH
            World.LOCK_PATCH = None
        for handle in getattr(self, "locks", ()):
            try:
                handle.close()
            except Exception:
                pass
        try:
            self.conn.close()
        finally:
            self.roots.close()
            if self.saved_wt is None:
                os.environ.pop("BVH_PATH_WT", None)
            else:
                os.environ["BVH_PATH_WT"] = self.saved_wt
            sys.pycache_prefix = self.saved_prefix
            if self.saved_cache_env is None:
                os.environ.pop("PYTHONPYCACHEPREFIX", None)
            else:
                os.environ["PYTHONPYCACHEPREFIX"] = self.saved_cache_env

    # -- the store's facts ----------------------------------------------
    def activity(self):
        """What really happened: the counts the run's own guard reads.

        A create that landed on the host, a prompt that reached it, a Done ask
        that was made, and a kill that died while the store held an open write
        (an open remote-write intent or a WAL with pages in it). A run whose
        drawn steps should have produced one of these and produced none is not
        a pass, however quiet its invariants are.
        """
        body = dict(self.counts)
        try:
            body["done_asks"] = int(self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE entity_type=? AND "
                "json_extract(payload, '$.state')=?",
                (dispatch.ENTITY_ASK_ITEM, dispatch.ASK_ASKED)).fetchone()[0])
        except Exception:                      # noqa: BLE001 - a swapped store
            body["done_asks"] = 0
        return body

    def opened_write(self):
        """Is a write open in the store now, or pages uncheckpointed in its WAL?"""
        open_rows = 0
        try:
            open_rows = int(self.conn.execute(
                "SELECT COUNT(*) FROM remote_write_intents WHERE state IN "
                "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchone()[0])
        except Exception:                      # noqa: BLE001 - unreadable is 0
            open_rows = 0
        wal = 0
        for name in ("%s-wal" % self.roots.db, "%s-journal" % self.roots.db):
            path = Path(name)
            if path.exists():
                wal = max(wal, path.stat().st_size)
        return bool(open_rows) or wal > 0

    def _count_activity(self):
        creates = int(getattr(self.host, "creates", 0) or 0)
        prompts = len(getattr(self.host, "prompts_sent", ()) or ())
        self.counts["lanes_started"] += max(0, creates - self._seen["creates"])
        self.counts["prompts_landed"] += max(0, prompts - self._seen["prompts"])
        self._seen = {"creates": creates, "prompts": prompts}

    def slots(self):
        return self.conn.execute(
            "SELECT id, lane, session_id, lease_id, state FROM slot_leases "
            "WHERE state='held'").fetchall()

    def leases(self):
        return self.conn.execute("SELECT * FROM leases WHERE state='held'"
                                 ).fetchall()

    def session_rows(self):
        return {row["sid"]: row["state"] for row in self.conn.execute(
            "SELECT sid, state FROM sessions")}

    def intents(self):
        out = []
        for row in self.conn.execute("SELECT payload FROM events WHERE "
                                     "entity_type='start_intent'"):
            try:
                out.append(json.loads(row["payload"] or "{}"))
            except ValueError:
                continue
        return out

    def open_intents(self):
        return [one for one in self.intents() if one.get("state") == "open"]

    def live(self):
        """The sessions the host holds now, by id."""
        return set(self.host.sessions)

    def lane_row(self, lane):
        """The newest row of a lane, if the ledger holds one."""
        row = self.conn.execute(
            "SELECT sid FROM sessions WHERE lane=? ORDER BY rowid DESC LIMIT 1",
            (lane,)).fetchone()
        return None if row is None else row["sid"]

    def lane_session(self):
        """The lane's session: the one the host holds, else the newest row.

        A marker names the session whose process ended, and that session may be
        off the host already — the ledger's row still names it (Z1).
        """
        for sid, one in self.host.sessions.items():
            if (one.get("metadata") or {}).get("lane") == LANE:
                return sid
        row = self.conn.execute(
            "SELECT sid FROM sessions WHERE lane=? ORDER BY rowid DESC LIMIT 1",
            (LANE,)).fetchone()
        return None if row is None else row["sid"]

    def comments(self):
        return list(self.tracker.comments.get(TICKET, ()))

    def asides(self):
        import pages
        folder = pages.aside_path(self.roots.state)
        return sorted(folder.glob("*.line")) if folder.is_dir() else []

    # -- the invariants -------------------------------------------------
    def faults(self):
        """Every invariant the state breaks, as (name, subject, detail)."""
        self._count_activity()
        out = []
        live = self.live()
        rows = self.session_rows()
        slots = [dict(one) for one in self.slots()]
        leases = [dict(one) for one in self.leases()]
        open_intents = self.open_intents()
        intending = {one.get("lane") for one in open_intents}
        order = {sid: index for index, sid in enumerate(self.host.sessions)}

        # 1. at most one live host session for a lane
        by_lane = {}
        for sid, one in self.host.sessions.items():
            lane = (one.get("metadata") or {}).get("lane") or one.get("title")
            by_lane.setdefault(lane, []).append(sid)
        for lane, sids in by_lane.items():
            if len(sids) > 1:
                out.append(("one live session per lane", lane, sorted(sids)))

        # 2. at most one held slot for a lane
        held_by_lane = {}
        for slot in slots:
            held_by_lane.setdefault(slot["lane"], []).append(slot["id"])
        for lane, ids in held_by_lane.items():
            if len(ids) > 1:
                out.append(("one slot per lane", lane, ids))

        # 3. two honest ticks leave no lease and no slot without a live session
        #    or an open intent
        if self.honest >= 2:
            for lease in leases:
                if lease["kind"] != "session":
                    continue
                mine = [one for one in slots
                        if one["lease_id"] == lease["id"]]
                owner = str(lease["scope"]).split("/")[0]
                if not mine and not any(
                        one.get("lease_id") == lease["id"]
                        for one in open_intents):
                    out.append(("a session lease with nothing behind it",
                                lease["id"], lease["scope"]))
            for slot in slots:
                if slot["session_id"] in live:
                    continue
                if slot["lane"] in intending:
                    continue
                out.append(("a slot with no live session or open intent",
                            slot["session_id"], slot["lane"]))

        # 4. a session the ledger closed is never prompted again: the pair's
        #    own record is the evidence, and a row that says closed says so too
        ended = {sid for sid, state in rows.items()
                 if state in ("closed", "missing")}
        for row in self.conn.execute(
                "SELECT entity_id FROM events WHERE entity_type='session' AND "
                "id LIKE 'session_end:%'"):
            ended.add(row["entity_id"])
        closed_counts = getattr(self, "_closed_counts", None)
        if closed_counts is None:
            closed_counts = self._closed_counts = {}
        for sid in ended:
            sent = [one for one in self.host.prompts_sent if one[0] == sid]
            if sid not in closed_counts:
                closed_counts[sid] = len(sent)
                continue
            if len(sent) > closed_counts[sid]:
                out.append(("an ended session was prompted", sid,
                            sent[closed_counts[sid]:]))

        # 5. a running turn holds exactly one slot and one session lease (X2).
        #    A stored swapped out from under the governor takes the cap's rows
        #    with it, so this one is asked only of the governor's own store.
        for sid, one in ({} if getattr(self, "foreign", False)
                         else self.host.sessions).items():
            if str(one.get("activity") or "").lower() not in ("turn", "busy"):
                continue
            mine = [slot for slot in slots
                    if str(slot["session_id"]).casefold() == str(sid).casefold()]
            if len(mine) != 1:
                out.append(("a running turn without exactly one slot", sid,
                            [slot["id"] for slot in mine]))
                continue
            linked = [lease for lease in leases
                      if lease["id"] == mine[0].get("lease_id")]
            if len(linked) != 1:
                out.append(("a running turn whose slot has no held lease", sid,
                            (mine[0]["id"], mine[0].get("lease_id"))))

        # 6. a lane with work due is prompted within three honest ticks, or the
        #    tick names why not (X1)
        marks = getattr(self, "_prompt_marks", None)
        if marks is None:
            marks = self._prompt_marks = {}
        last = getattr(self, "last", None)
        named = set()
        if last is not None:
            for one in list(last.dispatch.get("refused") or ()) + list(
                    last.dispatch.get("no_start") or ()):
                # a *refusal* names why, not a no-op: "no reason to wake this
                # lane" is the fault itself when the lane never had its first
                # prompt (X1), so only an entry carrying a code counts as named
                if isinstance(one, dict) and one.get("lane") and one.get("code"):
                    named.add(one["lane"])
        for lane in {str(one.get("metadata", {}).get("lane"))
                     for one in self.host.sessions.values()} - {None}:
            if self.session_rows().get(self.lane_row(lane) or "", "") not in (
                    "active", "idle"):
                continue
            sids = [sid for sid, one in self.host.sessions.items()
                    if (one.get("metadata") or {}).get("lane") == lane]
            if not sids:
                continue
            idle = all(str((self.host.sessions[sid].get("activity") or "")
                           ).lower() == "idle" for sid in sids)
            if not idle:
                marks.pop(lane, None)
                continue
            count = len([one for one in self.host.prompts_sent
                         if one[0] in sids])
            when, seen = marks.get(lane, (self.honest, count))
            if count != seen:
                marks[lane] = (self.honest, count)
                continue
            if self.honest - when >= 3 and lane not in named:
                out.append(("an idle lane with work due was not prompted and "
                            "nothing named why", lane, (sids, count,
                                                        self.honest - when)))
            marks.setdefault(lane, (when, seen))

        # 7. one reason, one prompt id: a retry carries the same id, which the
        #    host refuses as used, so two ids for one reason is the fault — and
        #    that is what the reason records themselves say.

        # 6. one page per condition: no two delivered comments carry one key
        seen = {}
        for comment in self.comments():
            for word in str(comment.body or "").split():
                if not word.startswith("bvh:page:"):
                    continue
                if word in seen:
                    out.append(("one page per condition", word,
                                [seen[word], comment.comment_id]))
                seen[word] = comment.comment_id

        # 7. a marker's evidence is never lost: every aside file has content
        for path in self.asides():
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                out.append(("a marker's aside cannot be read", str(path), None))
                continue
            if not text.strip():
                out.append(("a marker's aside is empty", str(path), None))
        return out


def _kill_at(world, point):
    """Patch one point of the tick to die there; return the undo."""
    governor = world.governor
    adapter = governor.host
    undos = []

    def after(target, name, dying=point):
        """The real call, then the death: the state it wrote stays."""
        real = getattr(target, name)
        own = getattr(target, "__dict__", {})
        had = name in own

        def patched(*args, **kwargs):
            result = real(*args, **kwargs)
            raise Killed(dying)

        def undo():
            if had:
                setattr(target, name, real)
            elif name in getattr(target, "__dict__", {}):
                delattr(target, name)
        setattr(target, name, patched)
        undos.append(undo)

    if point == "lease":
        after(governor.leases(), "acquire")
    elif point == "slot":
        gate = getattr(adapter, "slots", None)
        if gate is not None:
            after(gate, "take")
        else:
            # the gate is wired on the first tick, so the class is the seam
            real = caps.SlotGate.take

            def patched(*args, **kwargs):
                result = real(*args, **kwargs)
                raise Killed(point)
            caps.SlotGate.take = patched
            undos.append(lambda: setattr(caps.SlotGate, "take", real))
    elif point == "create":
        after(adapter, "create")
    elif point == "row":
        after(adapter, "_write_row")
    elif point == "rename":
        real = caps.rename_slot

        def patched(*args, **kwargs):
            result = real(*args, **kwargs)
            raise Killed(point)
        caps.rename_slot = patched
        undos.append(lambda: setattr(caps, "rename_slot", real))
    elif point == "bindrun":
        after(dispatch, "_bind_run")
    elif point == "record":
        after(governor, "_record")
    elif point == "publish":
        after(governor, "_publish")
    else:
        raise ValueError("%r is not a kill point" % (point,))

    def undo():
        for one in reversed(undos):
            try:
                one()
            except Exception:
                pass
    return undo


#: The lock the machine's governors are judged against: four components, the
#: versions the readings below start at.
LOCK = {"schema": "bvh.versions/v1",
        "components": {
            "kimi_code": {"version": "2.10.2", "licence": "proprietary",
                          "sha256": None},
            "superpowers": {"version": "7.0.1", "licence": "MIT",
                            "sha256": None},
            "gitleaks": {"version": "8.28.0", "licence": "MIT", "sha256": None},
            "python": {"version": "3.10", "licence": "PSF-2.0", "sha256": None}}}


def _plain(path):
    """A read-only connection to whatever the file is now (a newer schema too)."""
    import sqlite3
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _hold_open(path):
    """Hold one file with Windows sharing denied: a second open is a sharing
    violation, which is what the tick must retry rather than delete."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                                   wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE)
    GENERIC_READ = 0x80000000
    OPEN_EXISTING = 3
    handle = kernel.CreateFileW(str(path), GENERIC_READ, 0, None,
                                OPEN_EXISTING, 0, None)
    if handle == wintypes.HANDLE(-1).value or handle in (None, 0):
        raise OSError("the marker cannot be held open")
    return _Held(kernel, handle, str(path))


class _Held:
    def __init__(self, kernel, handle, path=None):
        self.kernel = kernel
        self.handle = handle
        self.path = path

    def close(self):
        if self.handle is None:
            return
        self.kernel.CloseHandle(self.handle)
        self.handle = None


def _marker(world, kind="good", sid=None):
    """One ended-marker: good, half-written, or held open by a sharing lock."""
    world.ended.mkdir(parents=True, exist_ok=True)
    if sid is None:
        sid = world.lane_session()
    if sid is None:
        world.markers = getattr(world, "markers", 0) + 1
        sid = "sess-%s-%d" % (kind, world.markers)
    folder = world.roots.tmp / sid
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "wire.jsonl"
    log.write_text(LOG, encoding="utf-8")
    trace = folder / "trace.db"
    state_schema.open_trace(trace, create=True).close()
    world.conn.execute("INSERT OR IGNORE INTO sessions(sid, name, state) "
                       "VALUES(?, ?, 'active')", (sid, ">> " + LANE))
    world.conn.commit()
    # the marker arrives because that session's process ended, so its turn is
    # over on the host: an idle session, which is the one a wake would prompt
    world.host.finish(sid)
    body = json.dumps({"sid": sid, "log": str(log), "trace": str(trace)})
    path = world.ended / ("%s.json" % sid)
    if kind == "half":
        body = body[:len(body) // 2]
    # the action's own lock on this path goes first: a marker written over a
    # file the machine still holds open is the machine's fault, not the
    # governor's (X5)
    for one in list(getattr(world, "locks", ())):
        if one.path is not None and os.path.normcase(one.path) == \
                os.path.normcase(str(path)):
            one.close()
            world.locks.remove(one)
    path.write_text(body, encoding="utf-8")
    if kind == "locked":
        world.locks = getattr(world, "locks", [])
        world.locks.append(_hold_open(path))
    return path


def actions():
    """(name, callable) pairs: the honest ones and the hostile ones."""

    def tick_once(world):
        world.last_report = world.governor.run_tick()
        world.honest += 1

    def kill(world, point="create"):
        undo = None
        world.hostile += 1
        world.honest = 0
        try:
            try:
                undo = _kill_at(world, point)
                world.governor.run_tick()
            except Killed:
                # the death landed: was a write open when it did?
                if world.opened_write():
                    world.counts["write_kills"] += 1
        finally:
            if callable(undo):
                undo()
        world.stop()
        world.start()

    def lost(world, when="after"):
        """The create's reply lost before the act, or after it landed."""
        world.hostile += 1
        world.honest = 0
        world.host.lose_on = ("create", when)
        try:
            world.governor.run_tick()
        except Exception:
            pass

    def late(world):
        """A create that lands only after a few listings have gone by."""
        world.hostile += 1
        world.honest = 0
        world.host.delay_listings = 6
        try:
            world.governor.run_tick()
        except Exception:
            pass

    def gone(world):
        """The host has lost the lane's session (a deleted idle session)."""
        world.hostile += 1
        world.honest = 0
        for sid, one in list(world.host.sessions.items()):
            if (one.get("metadata") or {}).get("lane") == LANE:
                world.host.delete(sid)

    def down(world):
        world.hostile += 1
        world.honest = 0
        world.host.outage = True

    def up(world):
        world.host.outage = False

    def restart(world):
        world.hostile += 1
        world.honest = 0
        world.host.restart()

    def marker(world, kind="good", sid=None):
        world.hostile += 1
        _marker(world, kind, sid)

    def done(world):
        world.hostile += 1
        world.conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, revision, "
            "opened_at, updated_at) VALUES(?, ?, 'DONE', 0, '', '')",
            (TICKET, "the ticket"))
        world.conn.commit()

    def cap(world):
        world.hostile += 1
        world.roots.cap_override = True
        world.governor.meter().record_reading(
            dict(gov_kit.reading(), free_bytes=1, provider_in_flight=0,
                 provider_input_tokens=0), at=world.governor.now())

    def store_newer(world):
        """The store becomes one version newer: every tick must refuse it."""
        world.hostile += 1
        world.stop()
        world.conn.close()
        if world.roots.db.exists():
            world.roots.db.unlink()
        world.roots.newer_store().close()
        world.conn = _plain(world.roots.db)
        world.foreign = True
        world.start()

    def store_back(world):
        """A store of this version again, empty: the next tick reads one."""
        world.hostile += 1
        world.stop()
        world.conn.close()
        if world.roots.db.exists():
            world.roots.db.unlink()
        world.conn = world.roots.store()
        world.foreign = False
        world.start()

    def lock_drift(world):
        """The host moved on by itself: the seat refuses the next start."""
        world.hostile += 1
        world.honest = 0
        world.readings = dict(world.readings, kimi_code={"version": "9.9.9",
                                                         "sha256": None})
        world._observe()

    def lock_ok(world):
        world.readings = dict(world.readings, kimi_code={
            "version": LOCK["components"]["kimi_code"]["version"],
            "sha256": None})
        world._observe()

    def dead_leg(world):
        """The first leg of the seat is not in the roster: the second runs."""
        world.hostile += 1
        world.honest = 0
        world.legs = ["not/in-the-roster", "fake/two"]

    def leg_ok(world):
        world.legs = ["fake/one"]

    def refuse(world, route="prompt"):
        """The host refuses one call of this route, then answers again."""
        world.hostile += 1
        world.honest = 0
        world.host.error = (40001, "the host will not take it")
        world.host.error_on = route

    def watch(world):
        """An armed watch whose deadline has passed: one recorded reason."""
        import reasons
        world.hostile += 1
        watch_id = "w%d" % (len(world.watched) + 1)
        reasons.arm_watch(world.governor.store(), world.conn, LANE, watch_id,
                          "2000-01-01T00:00:00Z")
        world.watched.append(watch_id)

    def finish(world):
        """The lane's turn ends on the host (the session goes idle)."""
        for sid in list(world.host.sessions):
            world.host.finish(sid)

    return {
        "tick": tick_once,
        "kill": kill,
        "lost": lost,
        "late": late,
        "gone": gone,
        "down": down,
        "up": up,
        "restart": restart,
        "marker": marker,
        "done": done,
        "cap": cap,
        "watch": watch,
        "store_newer": store_newer,
        "store_back": store_back,
        "lock_drift": lock_drift,
        "lock_ok": lock_ok,
        "dead_leg": dead_leg,
        "leg_ok": leg_ok,
        "refuse": refuse,
        "finish": finish,
    }


def run_sequence(world, sequence, actions_map):
    """Run the steps, checking the invariants after each; return the first fault."""
    for index, (name, kwargs) in enumerate(sequence):
        try:
            actions_map[name](world, **kwargs)
        except Killed:
            pass
        except tick.GovRefused as exc:          # a tick's own typed refusal
            world.refusals.append({"at": index, "step": name,
                                   "code": exc.code, "detail": str(exc)[:300]})
        except BaseException as exc:            # noqa: BLE001 - a step's fault
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return {"at": index, "step": (name, dict(kwargs)),
                    "invariant": "an untyped escape from the tick",
                    "detail": "%s: %s" % (type(exc).__name__, exc)}
        if name in ("tick", "late", "lost", "kill"):
            world.last = getattr(world, "last_report", None)
        done = world.faults()
        if done:
            return {"at": index, "step": (name, dict(kwargs)),
                    "invariant": done[0][0], "detail": done[0][1:],
                    "also": done[1:]}
    return None


def shrink(world_factory, sequence, actions_map, failing):
    """Drop steps while the fault stays: the shortest sequence that shows it."""
    best = list(sequence[:failing["at"] + 1])
    changed = True
    while changed:
        changed = False
        for index in range(len(best) - 1):
            candidate = best[:index] + best[index + 1:]
            if not candidate:
                continue
            fault = _run(world_factory, candidate, actions_map)[0]
            if fault is not None and fault["invariant"] == failing["invariant"]:
                best = candidate
                changed = True
                break
    return best


def _run(world_factory, sequence, actions_map):
    """(first fault or None, what the world really did)."""
    world = world_factory()
    try:
        world.start()
        fault = run_sequence(world, sequence, actions_map)
        return fault, world.activity()
    finally:
        world.close()


#: The drawn steps: honest ticks and every hostile scene the review ran.
STEPS = (
    (("tick", {}),) * 5
    + tuple(("kill", {"point": point}) for point in KILL_POINTS)
    + (("lost", {"when": "after"}), ("lost", {"when": "before"}),
       ("late", {}), ("gone", {}), ("down", {}), ("up", {}),
       ("restart", {}), ("finish", {}), ("finish", {}),
       ("marker", {"kind": "good"}), ("marker", {"kind": "good"}),
       ("marker", {"kind": "half"}),
       ("marker", {"kind": "locked"}), ("done", {}), ("cap", {}),
       ("watch", {}), ("lock_drift", {}), ("lock_ok", {}),
       ("dead_leg", {}), ("leg_ok", {})))


def sequences(count=40, seed=20261224, length=5):
    """`count` sequences of 2 to `length` steps, one fixed seed."""
    import random
    drawn = random.Random(seed)
    for _ in range(count):
        yield [drawn.choice(STEPS) for _ in range(drawn.randint(2, length))]


#: Steps that can legitimately stop the next tick from starting a lane: a
#: store the governor refuses, a paused cap, a refused seat, a host down, a lane
#: gone and a ticket already Done. A tick after one of these starting nothing is
#: not a missing count.
BLOCKERS = ("store_newer", "lock_drift", "dead_leg", "cap", "done", "down",
            "gone")


def _free_tick(sequences):
    """Was a tick drawn with no blocker before it in its own sequence?"""
    for sequence in sequences:
        seen = set()
        for name, _arguments in sequence:
            if name == "tick" and not (seen & set(BLOCKERS)):
                return True
            seen.add(name)
    return False


def _kill_points(sequences):
    """The kill points the draw names (the action's default is `create`)."""
    points = set()
    for sequence in sequences:
        for name, arguments in sequence:
            if name == "kill":
                points.add((arguments or {}).get("point") or "create")
    return points


def missing_activity(counts, sequences=()):
    """The counts the draw should have reached but did not, with the reason.

    A free tick starts a lane and its start sends a prompt; a kill at `record`
    or `publish` dies inside a write whatever the other steps did; a Done ask
    needs a `done`, a `marker` and a `tick` after them in one sequence. A count
    of zero where the draw made one unavoidable is a failure by name, never a
    quiet pass — a double that starts nothing cannot hide behind invariants
    that never fire.
    """
    missing = {}
    free_tick = _free_tick(sequences)
    if free_tick and counts.get("lanes_started", 0) == 0:
        missing["lanes_started"] = "a tick with no blocker before it was drawn"
    if (free_tick or counts.get("lanes_started")) and \
            counts.get("prompts_landed", 0) == 0:
        missing["prompts_landed"] = ("a lane started, or a free tick was "
                                     "drawn")
    if ({"record", "publish"} & _kill_points(sequences)) and \
            counts.get("write_kills", 0) == 0:
        missing["write_kills"] = "a kill at `record` or `publish` was drawn"
    if _ask_possible(sequences) and counts.get("done_asks", 0) == 0:
        missing["done_asks"] = ("a sequence drew a done, a marker and a tick "
                                "after them, with a branch step")
    return missing


#: A Done ask reads a bound branch and a PR head; no step of this draw creates
#: one (the honest-sequence test does, and it is where an ask is shown). If a
#: step that binds a branch is added, the Done-ask guard turns on by itself.
BRANCH_STEPS = ("branch", "pr")


def _ask_possible(sequences):
    """Could any sequence of this draw reach a Done ask?

    `done`, a good `marker` and a `tick` after them are necessary, and so is a
    branch the code host answers a head for; the draw creates none, so the
    random run counts asks and expects none.
    """
    names = {name for sequence in sequences for name, _arguments in sequence}
    if not (set(BRANCH_STEPS) & names):
        return False
    for sequence in sequences:
        step_names = [name for name, _arguments in sequence]
        if "done" not in step_names or "marker" not in step_names:
            continue
        later = max(step_names.index("done"), step_names.index("marker"))
        if "tick" in step_names[later:]:
            return True
    return False


def run(count=40, seed=20261224, length=5, world_factory=None, quiet=False):
    """Run the sequences; print the shortest failing sequence; return a summary."""
    actions_map = actions()
    factory = world_factory or World
    failures, started = [], time.perf_counter()
    drawn, counts, drawn_sequences = {}, {
        "lanes_started": 0, "prompts_landed": 0, "done_asks": 0,
        "write_kills": 0}, []
    index = -1
    for index, sequence in enumerate(sequences(count, seed, length)):
        drawn_sequences.append(sequence)
        for name, _arguments in sequence:
            drawn[name] = drawn.get(name, 0) + 1
        fault, done = _run(factory, sequence, actions_map)
        for name, value in done.items():
            counts[name] = counts.get(name, 0) + int(value or 0)
        if fault is not None:
            failures.append((index, sequence, fault))
            if not quiet:
                print("sequence %d fails at %r: %s (%r)"
                      % (index, fault["step"], fault["invariant"],
                         fault["detail"]), flush=True)
            if len(failures) >= 3:
                break
    spent = time.perf_counter() - started
    missing = missing_activity(counts, drawn_sequences) if not failures else {}
    for name, why in sorted(missing.items()):
        failures.append((-1, [], {
            "at": -1, "step": None,
            "invariant": "a count the draw should have reached: %s is 0" % name,
            "detail": why}))
        if not quiet:
            print("no %s although %s" % (name, why), flush=True)
    summary = {"sequences": index + 1, "failing": len(failures),
               "seconds": round(spent, 1), "seed": seed, "length": length,
               "counts": counts, "drawn": drawn,
               "missing": sorted(missing)}
    if failures:
        index, sequence, fault = failures[0]
        short = shrink(factory, sequence, actions_map, fault) if sequence else None
        summary.update(invariant=fault["invariant"], detail=str(fault["detail"]),
                       shortest=short)
        if not quiet:
            print("summary of the first failure: %s (%s)"
                  % (fault["invariant"], fault["detail"]), flush=True)
            if short is not None:
                print("shortest sequence that shows it: %r" % (short,))
    if not quiet:
        print("%(sequences)d sequences in %(seconds).1fs (seed %(seed)d, length "
              "%(length)d); %(failing)d with a fault; counts %(counts)s"
              % summary, flush=True)
    return summary


def main(argv=None):
    """`python scenario_machine.py --seed S --count N --length L` (W15, X6)."""
    import argparse
    import json
    parser = argparse.ArgumentParser(prog="scenario_machine")
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--length", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    summary = run(args.count, args.seed, args.length, quiet=args.json)
    if args.json:
        print(json.dumps(summary, sort_keys=True, default=str))
    return 1 if summary["failing"] else 0


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(main())
