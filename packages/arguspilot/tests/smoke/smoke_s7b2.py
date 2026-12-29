#!/usr/bin/env python3
"""smoke_s7b2 — lane 2 of S7b's smoke: the lane floor, the stall, the dead-man.

Each case drives the **shipped governor as a process of its own**, through the
release definition's own command (`install_release.task_definition` builds it:
the release's interpreter, the release's entry point, the release's config,
`--once`), over a state root in the caller's scratch folder, with the strict
fake host as a server process of its own (`smoke/host_server.py` over
`fake_host.FakeHost`) and the tracker as a file that outlives a governor run
(`tests/durable_tracker.py`). No live host, no live tracker, no live provider;
the only network is loopback, and the only remote write is a comment on the
case's own tracker file.

What each case measures, and from where:

* **floor** — 12 injected work items over 12 lanes, the computed cap 3, items
  finishing, failing and holding in a seeded order. The lane count per tick is
  read from the ledger (the cap decision's held-slot count, the reading the tick
  took itself), never from this script's own ideas: the idle ticks are counted
  from the ledger.
* **stall** — a lane whose progress stands still (missed-progress page), a turn
  that ended with its work open and no armed watch (resumed once), a passing
  provider error (resumed once in the same session after its wait), a permanent
  one (held and reported), an armed watch whose deadline passed (woken once).
* **deadman** — the shipped rule's own logic `deadman.run_rule` against the
  tracker file's clock and page channel: healthy, stale, repeated, restarted,
  and a governor that restarts by itself. Times are the rule's clock's.
* **pages** — the three page types of 4.10 delivered exactly once on the case's
  page channel: dead-man, missed progress, open scan incident; a repeat in later
  ticks and after a restart sends nothing more.

Run:
  python packages/arguspilot/tests/smoke/smoke_s7b2.py --seed 20261225 \
      --count 14 --root <scratch> [--cases floor,stall,deadman,pages]
One line per case on stdout, with its measured numbers; the same numbers in
`<root>/smoke-report.json`. Exit 0 only when every case that ran passed.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TESTS = _HERE.parent
_PKG = _TESTS.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _TESTS,
              _PKG / "gov", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import install_release  # noqa: E402
import deadman  # noqa: E402
import preflight  # noqa: E402
import state_schema  # noqa: E402

REVISION = "1c011f4fb183807f7821a0062c615c448f308283"
TICKET = "PROJ-1"          # StrictTracker's seeded ticket: the page issue
HEARTBEAT_TICKET = "S7B2-HB"   # the beat's own issue, never the page channel
PAGE_SIZE = 50
CAP = {"lane_peak_bytes": 1024 ** 3, "provider_max_in_flight": 3,
       "provider_max_input_tokens": 10 ** 9, "tokens_per_lane": 1,
       "max_reading_age_seconds": 600}
SEATS = {"seats": {"orchestrator": {"model_scoped": True,
                                    "routes": [{"model": "fake/one"}]}}}
ROSTER = ["fake/one", "fake/two"]
PYTHON = sys.executable


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def junction(link, target):
    """One directory junction (a Windows link that needs no privilege)."""
    link = Path(link)
    if link.exists():
        return link
    link.parent.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True)
    if done.returncode != 0 or not link.is_dir():
        raise RuntimeError("the junction %s -> %s was refused: %s"
                           % (link, target, (done.stdout or done.stderr)[:300]))
    return link


class Case:
    """One case's world: the release, the root, the host process, the tracker."""

    def __init__(self, root, name, *, cap=None, wait_base_s=None, targets=None,
                 machine=False):
        self.name = name
        self.root = Path(root) / name
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True)
        self.gov = self.root / "gov"
        self.release = self.gov / "releases" / REVISION
        self.control = self.root / "control.db"
        self.state = self.root / "state"
        self.spool = self.root / "spool"
        self.custody = self.root / "custody"
        self.sessions = self.root / "sessions"
        self.host_dir = self.root / "host"
        self.tracker_path = self.root / "tracker.json"
        self.tmp = self.root / "tmp"
        for one in (self.state, self.spool, self.custody, self.sessions,
                    self.host_dir, self.tmp):
            one.mkdir(parents=True, exist_ok=True)
        conn = state_schema.open_control(self.control, create=True)
        state_schema.set_incidents_source(conn, "control.db")
        conn.close()
        seeds = {one["tracker_ticket"]: {"state": "In Progress",
                                        "title": one["key"]}
                 for one in (targets or [])}
        seeds[HEARTBEAT_TICKET] = {"state": "In Progress",
                                   "title": "the governor's beat"}
        self.tracker = durable_tracker.JsonTracker(self.tracker_path,
                                                  seed_tickets=seeds)
        self.targets = list(targets or [])
        self.cap = dict(cap or CAP)
        self.wait_base_s = wait_base_s
        # the kit's machine (a runner has no Kimi, no plugin and no gitleaks):
        # written only when the caller asks; the long command keeps this machine's
        if machine:
            gov_kit.machine_env(self.root)
        self._seed_plans()
        # a start places its lane's folder from a real clone (Q13): the kit's
        # one helper makes it, and its base is the branch the same helper pushes
        self._kit = gov_kit.Roots()
        self.checkout, self.checkout_sha = self._kit.checkout()
        self._build_release()
        self._write_config()
        self.host = subprocess.Popen(
            [PYTHON, "-B", str(_HERE / "host_server.py"),
             "--instances", str(self.host_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=self.env())
        ready = json.loads(self.host.stdout.readline())
        if not ready.get("ready"):
            raise RuntimeError("the host did not start: %r" % (ready,))
        self.host_pid = ready["pid"]
        self.ticks = []

    # -- the release ------------------------------------------------------
    def _build_release(self):
        """The release: the code as a copy, a launcher copy of the interpreter.

        The shipped release carries its own interpreter and standard library,
        and its installer's case is lane 3's; here the code is a copy (so the
        release comparison has real files to hash) and `runtime/` holds the
        launcher and its DLLs, with `PYTHONHOME` naming the machine's 3.10
        standard library. That deviance is stated in the case report: the
        smoke's subject is the governor's own process, not the installer.
        """
        self.release.mkdir(parents=True, exist_ok=True)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "test-reports",
                                        "*.log")
        for tree in ("core", os.path.join("packages", "arguspilot")):
            self._export(_REPO / tree, self.release / tree, ignore)
        runtime = self.release / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        home = Path(PYTHON).parent
        for name in ("python.exe", "pythonw.exe", "python310.dll", "python3.dll",
                     "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"):
            source = home / name
            if source.is_file():
                shutil.copy2(source, runtime / name)
        self.python_home = home
        self.config_path = self.release / "config.json"
        lock = self.root / "versions.lock.json"
        if (self.root / "machine").is_dir():
            gov_kit.machine_lock(self.root, environment=self.env(), lock=lock)
        else:
            observed = preflight.observe_all()
            lock.write_text(json.dumps(
                {"schema": "bvh.versions/v1",
                 "components": {name: {"version": value.get("version"),
                                       "licence": "n/a", "sha256": None}
                                for name, value in observed.items()}}, indent=2),
                encoding="utf-8")
        self.lock = lock

    # -- the plan the start's order reads ----------------------------------
    def _seed_plans(self):
        """The owner's plan for each target's ticket (see `gov_kit.seed_plans`)."""
        gov_kit.seed_plans(self.control, self.tracker, self.targets)

    def _write_config(self):
        project = self._project()
        body = {"db": str(self.control), "spool": str(self.spool),
                "state": str(self.state), "custody": str(self.custody),
                "gov": str(self.gov), "sessions": str(self.sessions),
                "manifest": str(self.release / "release-manifest.json"),
                "authorized": str(self.gov / "authorized.json"),
                "adapters": "fake", "page_ticket": TICKET,
                "heartbeat_ticket": HEARTBEAT_TICKET,
                "targets": self.targets, "cap": dict(self.cap),
                "roster": list(ROSTER), "lock": str(self.lock),
                "seats": dict(SEATS), "fake_host": str(self.host_dir),
                "repo_checkout": str(self.checkout),
                "project": project,
                "project_sha256": hashlib.sha256(
                    json.dumps(project, sort_keys=True).encode("utf-8")
                ).hexdigest(),
                "fake_tracker": str(self.tracker_path)}
        if self.wait_base_s is not None:
            body["retry"] = {"wait_base_s": self.wait_base_s}
        self.config_path.write_text(json.dumps(body, indent=2),
                                    encoding="utf-8")
        manifest = {"schema": "bvh.release.manifest/1", "revision": REVISION,
                    "installed_at": "2026-01-01T00:00:00+00:00",
                    "source": "repo@" + REVISION,
                    "files": self._release_files()}
        (self.release / "release-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        (self.gov / "authorized.json").write_text(
            json.dumps({"revision": REVISION}), encoding="utf-8")
        self.definition = install_release.task_definition(self.release)
        self.manifest_files = len(manifest["files"])

    def _export(self, source, target, ignore):
        """One tree into the release: hard links where the volume allows them.

        A link is a copy of the bytes for the comparison's purposes (it hashes
        the file the release holds) and costs nothing to make; a different
        volume falls back to a copy.
        """
        for base, dirs, names in os.walk(str(source)):
            rel = os.path.relpath(base, str(source))
            out = target if rel == "." else target / rel
            out.mkdir(parents=True, exist_ok=True)
            for name in names:
                if ignore(os.path.join(base, name), [name]) == [name]:
                    continue
                try:
                    os.link(os.path.join(base, name), str(out / name))
                except OSError:
                    shutil.copy2(os.path.join(base, name), str(out / name))

    def _release_files(self):
        """Every file the release folder holds, hashed — what the installer writes.

        The three links are walked by `release.compare` (a junction is not a
        symlink to `os.walk`), so the manifest names what the comparison will
        find, exactly as an exported release does.
        """
        files = {}
        for base, dirs, names in os.walk(str(self.release)):
            dirs.sort()
            for name in sorted(names):
                full = Path(base) / name
                if full.name == "release-manifest.json":
                    continue
                files[str(full.relative_to(self.release)).replace("\\", "/")] = \
                    sha(full)
        return files

    def env(self):
        body = {key: value for key, value in os.environ.items()
                if key != "PYTHONPYCACHEPREFIX"}
        body.update(PYTHONDONTWRITEBYTECODE="1", TEMP=str(self.tmp),
                    TMP=str(self.tmp), BVH_ROOT=str(self.root),
                    PYTHONHOME=str(self.python_home))
        for key, value in (("STATE", self.state), ("CUSTODY", self.custody),
                           ("GOV", self.gov), ("SPOOL", self.spool),
                           ("SESSIONS", self.sessions), ("WT", self.root / "wt"),
                           ("CACHE", self.root / "cache")):
            body["BVH_PATH_" + key] = str(value)
        if (self.root / "machine").is_dir():
            # the kit's room (a runner's 25 GB would pause dispatch) and its
            # machine's paths, which the preflight's observers read in the child
            body.update(gov_kit.machine_env(self.root, write=False))
            parts = [str(gov_kit.LOW_DISK)] + [
                one for one in (body.get("PYTHONPATH") or "").split(os.pathsep)
                if one]
            body["PYTHONPATH"] = os.pathsep.join(parts)
        return body

    # -- the governor, as the release's own command -----------------------
    def tick(self):
        argv = list(self.definition["argv"])
        started = time.perf_counter()
        run = subprocess.run(argv, cwd=self.definition["working_directory"],
                             capture_output=True, text=True, env=self.env(),
                             timeout=300)
        report = None
        for line in reversed((run.stdout or "").splitlines()):
            if line.strip().startswith("{"):
                try:
                    report = json.loads(line)
                except ValueError:
                    report = None
                break
        spent = round(time.perf_counter() - started, 3)
        entry = {"rc": run.returncode, "report": report, "seconds": spent,
                 "stderr": (run.stderr or "")[-600:]}
        self.ticks.append(entry)
        if report is None:
            raise RuntimeError("the tick printed no report (rc %s): %s"
                               % (run.returncode, (run.stdout or "")[-400:]))
        return entry

    # -- the host, as its own process -------------------------------------
    def ask(self, body):
        self.host.stdin.write(json.dumps(body) + "\n")
        self.host.stdin.flush()
        return json.loads(self.host.stdout.readline())

    def host_state(self):
        return self.ask({"call": "state"}).get("sessions") or {}

    def session_of(self, lane):
        for sid, one in self.host_state().items():
            if (one.get("metadata") or {}).get("lane") == lane:
                return sid
        return None

    def finish(self, session, outcome="completed", error=None):
        return self.ask({"call": "finish", "session": session,
                         "outcome": outcome, "error": error})

    def prompt(self, session, text="go on"):
        return self.ask({"call": "prompt", "session": session, "text": text})

    # -- the ledger (read-only) -------------------------------------------
    def rows(self, sql, args=()):
        import sqlite3
        conn = sqlite3.connect(str(self.control))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def comments(self, ticket=TICKET):
        return self.tracker.comment_rows(ticket)

    def page_comments(self, word="bvh:page:"):
        """The case's page channel: a comment that carries a page key.

        A page's key is the intent key it was written under and, for the
        governor's own page path, also a word in its body; the rule's page body
        names no key, so both places are read.
        """
        return [one for one in self.comments()
                if word in str(one.get("body") or "")
                or str(one.get("key") or "").startswith(word)]

    # -- the project -------------------------------------------------------
    def _project(self):
        """The kit's project with this board's own words, selected for its keys."""
        return gov_kit.project_for_board(self.targets, prefix="S7B2")

    def close(self):
        try:
            self.ask({"call": "stop"})
        except Exception:                      # noqa: BLE001 - already gone
            pass
        try:
            self.host.wait(timeout=20)
        except Exception:                      # noqa: BLE001
            pass
        self._kit.close()


def _ticket(name):
    """The board's key for a case's lane name: a `fixture` key is prefixed.

    The kind's key table wants `<PREFIX>-<digits>`, and the project's selection
    is validated against it; the digits carry no leading zero, because the
    ledger's own key shape (`closure_scope._ticket_key`) has none and the bar
    refuses `S7B2-01` as "not a ticket key as the ledger writes it".
    """
    if name == "lane-a":
        return "S7B2-1"
    digits = "".join(ch for ch in str(name) if ch.isdigit()).lstrip("0")
    return "S7B2-" + (digits or "1")


def _targets(names):
    return [{"key": "t-" + name, "lane": "s7b2/" + name,
             "repo": "example/" + name, "tracker_ticket": _ticket(name),
             "base_ref": gov_kit.TARGET["base_ref"],
             "data_policy": {"scan": "secret-engine/v1", "fail_closed": True}}
            for name in names]


def _ok(case, entry):
    report = entry["report"] or {}
    return (entry["rc"] == 0 and not report.get("refused")
            and (report.get("release") or {}).get("ok") is True)


# -- (a) the lane floor -----------------------------------------------------
def floor(root, seed, ticks, machine=False, items=12):
    """`items` injected items, cap 3: the floor from the ledger, idle runs counted.

    Twelve is the long smoke's size; a CI node runs a few, and the arithmetic
    (`ready >= 3`, `busy` from the ledger) is the same at either size.
    """
    items = ["i%02d" % index for index in range(1, int(items) + 1)]
    drawn = random.Random(seed)
    # a seeded order: which items hold their turn to the end, which fail their
    # target's config, and when the rest finish
    order = list(items)
    drawn.shuffle(order)
    holds = set(order[:2])
    fails = set(order[2:4])
    # each finisher holds its turn for a seeded 2 to 3 ticks *after its own
    # start*, so an item that starts late is not finished the instant it starts
    finishes = {item: drawn.randint(2, 3) for item in order[4:]}
    targets, good = [], []
    for item in items:
        one = _targets([item])[0]
        one["tracker_ticket"] = _ticket(item)
        if item in fails:
            one["data_policy"] = {"scan": "no-such-engine/v9", "fail_closed": True}
        targets.append(one)
        if item not in fails:
            good.append(item)
    case = Case(root, "floor", targets=targets, machine=machine)
    failures = []
    try:
        done = set()
        running_since = {}
        dispatch_seen = []
        ready_before = []
        for number in range(1, ticks + 1):
            # the work that stands ready when this tick's reading is taken: the
            # items not yet finished and not one of the failed targets
            ready_before.append(len(good) - len(done))
            entry = case.tick()
            body = (entry["report"] or {}).get("dispatch") or {}
            dispatch_seen.append({
                "tick": number,
                "started": [one.get("lane") for one in body.get("started") or ()],
                "running": [one.get("lane") for one in body.get("running") or ()],
                "woken": [one.get("lane") for one in body.get("woken") or ()],
                "no_start": [(one.get("lane"), one.get("detail"))
                             for one in body.get("no_start") or ()],
                "refused": [(one.get("lane"), one.get("code"))
                            for one in body.get("refused") or ()]})
            if not _ok(case, entry):
                failures.append("tick %d did not complete: rc %s %s"
                                % (number, entry["rc"],
                                   (entry["report"] or {}).get("refused")))
            sessions = case.host_state()
            for item in items:
                lane = "s7b2/" + item
                sid = None
                for one, view in sessions.items():
                    if (view.get("metadata") or {}).get("lane") == lane:
                        sid = one
                if sid is None or item in holds or item in done:
                    continue
                running_since.setdefault(item, number)
                if item in finishes and number - running_since[item] >=                         finishes[item]:
                    case.finish(sid, "completed")
                    case.tracker.finish(_ticket(item), "Done")
                    done.add(item)
        readings = case.rows("SELECT at, provider_in_flight FROM cap_readings "
                             "ORDER BY rowid")
        decisions = case.rows("SELECT at, cap, terms FROM cap_decisions "
                              "ORDER BY rowid")
        # one decision per request and one per tick: the tick's own is the one
        # whose terms name this reading
        by_reading = {}
        for one in decisions:
            try:
                terms = json.loads(one["terms"] or "{}")
            except ValueError:
                continue
            slots = (terms or {}).get("slots") or {}
            if slots.get("reading_at"):
                by_reading[slots["reading_at"]] = (slots, one["cap"])
        # ready(t): the items still to be done at the start of each tick
        per_tick = []
        for index, reading in enumerate(readings):
            number = index + 1
            # N1: a lane started inside the meter's window is not in the
            # reading's in-flight count (the meter's own "used" holds it); the
            # ledger's busy count is the held slots the tick's decision counted
            slots, cap = by_reading.get(reading["at"], ({}, None))
            busy = int(slots.get("held_not_pending") or 0) + \
                int(slots.get("pending") or 0)
            if not slots:                      # a store without the terms
                busy = reading["provider_in_flight"]
            per_tick.append({"tick": number, "at": reading["at"],
                             "busy": busy,
                             "reading_busy": reading["provider_in_flight"],
                             "ready": (ready_before[index]
                                       if index < len(ready_before) else 0),
                             "cap": cap})
        idle = [one["tick"] for one in per_tick
                if one["ready"] >= 3 and one["busy"] < 3]
        longest, run = 0, 0
        for one in per_tick:
            if one["ready"] >= 3 and one["busy"] < 3:
                run += 1
                longest = max(longest, run)
            else:
                run = 0
        started = len({row["lane"] for row in case.rows(
            "SELECT lane FROM slot_leases")})
        report = {"case": "floor", "seed": seed, "ticks": len(readings),
                  "items": len(items), "cap": case.cap["provider_max_in_flight"],
                  "floor_ticks_held": sum(1 for one in per_tick
                                          if one["ready"] >= 3 and one["busy"] >= 3),
                  "ready_ticks": sum(1 for one in per_tick if one["ready"] >= 3),
                  "idle_ticks": idle, "longest_idle_run": longest,
                  "lanes_that_started": started, "per_tick": per_tick,
                  "dispatch": dispatch_seen,
                  "finishes": finishes, "holds": sorted(holds),
                  "fails": sorted(fails)}
        passed = (not failures and longest <= 2 and len(per_tick) == ticks
                  and started >= 3)
        if failures:
            report["failures"] = failures
        return report, passed
    finally:
        case.close()


# -- (b) the stall ----------------------------------------------------------
def stall(root, seed, ticks, machine=False):
    """Progress standing still, a resumed turn, a passing and a permanent failure."""
    case = Case(root, "stall", wait_base_s=2, targets=_targets(["lane-a"]), machine=machine)
    lane = "s7b2/lane-a"
    report = {"case": "stall", "seed": seed}
    failures = []
    try:
        first = case.tick()
        if not _ok(case, first):
            failures.append("the first tick did not start the lane")
        sid = case.session_of(lane)
        if not sid:
            failures.append("no session for the lane")
            report["failures"] = failures
            return report, False
        # (1) progress stands still: one missed-progress page, never a second
        aged = int((time.time() - 900) * 1000)
        _age(case, sid, aged)
        case.tick()
        first_pages = len([one for one in case.page_comments()
                           if "missed_progress" in one["body"]])
        case.tick()
        again = len([one for one in case.page_comments()
                     if "missed_progress" in one["body"]])
        report["missed_progress_pages"] = {"after_one_tick": first_pages,
                                          "after_two_ticks": again}
        if first_pages != 1 or again != 1:
            failures.append("the missed-progress page was not exactly once "
                            "(%s then %s)" % (first_pages, again))
        # a lane that moves is not paged (the host's own progress time moves)
        _age(case, sid, int(time.time() * 1000))
        case.tick()
        moved = len([one for one in case.page_comments()
                     if "missed_progress" in one["body"]])
        report["missed_progress_after_progress"] = moved
        if moved != 1:
            failures.append("a lane that made progress was paged again")
        # (2) the turn ends with its work open and no watch: resumed once
        case.finish(sid, "completed")
        case.tick()
        prompts = _prompts(case, lane)
        case.tick()
        after = _prompts(case, lane)
        report["resumed"] = {"prompts_after_one_tick": prompts,
                             "prompts_after_two_ticks": after}
        if after != prompts or prompts < 2:
            failures.append("the ended turn was not resumed exactly once "
                            "(%s then %s)" % (prompts, after))
        # (3) a passing provider error: one resume, in the same session, after
        #     its wait; then a permanent one: held and reported, never retried
        case.finish(sid, "completed",
                    error={"status_code": 429, "code": "rate_limited",
                           "message": "too many requests"})
        early = case.tick()
        report["passing_error_before_wait"] = _prompts(case, lane)
        time.sleep(2.4)
        due = case.tick()
        woken = [one for one in ((due["report"] or {}).get("dispatch") or {}
                                ).get("woken") or ()]
        same = case.session_of(lane)
        report["passing_error"] = {
            "prompts_before_wait": report["passing_error_before_wait"],
            "prompts_after_wait": _prompts(case, lane),
            "woken": [one.get("lane") for one in woken],
            "same_session": same == sid}
        if report["passing_error"]["prompts_after_wait"] <= \
                report["passing_error"]["prompts_before_wait"]:
            failures.append("the passing provider error was not resumed")
        if same != sid:
            failures.append("the retry ran in another session")
        case.finish(sid, "completed",
                    error={"status_code": 401, "code": "unauthorized",
                           "message": "the provider refused the token"})
        held_tick = case.tick()
        held = [one for one in (held_tick["report"] or {}).get("dispatch", {}
                ).get("no_start") or () if one.get("state") == "held"]
        prompts_held = _prompts(case, lane)
        case.tick()
        report["permanent_error"] = {
            "held": [one.get("lane") for one in held],
            "prompts_when_held": prompts_held,
            "prompts_after_two_ticks": _prompts(case, lane)}
        if not held:
            failures.append("the permanent failure was not held and named")
        if report["permanent_error"]["prompts_after_two_ticks"] != prompts_held:
            failures.append("the held lane was retried")
        # (4) an armed watch whose deadline has passed: woken once
        import ledger as ledger_module
        import reasons
        store = ledger_module.Ledger.open(case.control)
        try:
            reasons.arm_watch(store, store.connection(), lane, "w-smoke",
                              "2000-01-01T00:00:00Z")
        finally:
            store.close()
        watch_tick = case.tick()
        woken_watch = [one for one in (watch_tick["report"] or {}).get(
            "dispatch", {}).get("woken") or ()]
        after_watch = _prompts(case, lane)
        case.tick()
        report["watch"] = {"woken": [one.get("reason") for one in woken_watch],
                           "prompts": after_watch,
                           "prompts_after_two_ticks": _prompts(case, lane)}
        if not any(one.get("reason") == "watch_due" for one in woken_watch):
            failures.append("a passed watch deadline did not wake the lane")
        if report["watch"]["prompts_after_two_ticks"] != after_watch:
            failures.append("the watch woke the lane twice")
        if failures:
            report["failures"] = failures
        return report, not failures
    finally:
        case.close()


def _age(case, sid, epoch_ms):
    """Set one session's own progress time (the host's own field, driven)."""
    return case.ask({"call": "age", "session": sid, "updated_at": int(epoch_ms)})


def _prompts(case, lane):
    rows = case.rows("SELECT payload FROM events WHERE entity_type='prompt' "
                     "AND entity_id=? ORDER BY seq", (lane,))
    return len(rows)


# -- (c) the off-machine dead-man ------------------------------------------
def deadman_case(root, seed, ticks, machine=False):
    """The shipped rule's logic on the tracker file's clock and page channel."""
    case = Case(root, "deadman", targets=_targets(["lane-a"]), machine=machine)
    report = {"case": "deadman", "seed": seed}
    try:
        first = case.tick()
        if not _ok(case, first):
            report["failures"] = ["the beat tick did not complete"]
            return report, False
        beat = deadman.last_beat_epoch(_Comments(case, HEARTBEAT_TICKET))
        if beat is None:
            report["failures"] = ["the governor wrote no heartbeat to the tracker"]
            return report, False
        rule = deadman.rule_definition(heartbeat_ticket=HEARTBEAT_TICKET,
                                       page_ticket=TICKET, interval_s=60)
        state = {}
        runs = []

        def run(at, label, state_in):
            case.tracker.reload()
            answer = deadman.run_rule(
                rule, at=at, comments=_Comments(case, HEARTBEAT_TICKET),
                deliver=_deliver(case), read_back=_read_back(case),
                state=state_in, known=_known(case))
            runs.append({"label": label, "at": at,
                         "decision": answer["decision"].get("page"),
                         "page": answer.get("page")})
            return answer

        healthy = run(beat + 60, "healthy", state)
        state = healthy["state"]
        stale_at = beat + deadman.STALE_AFTER_S + 1
        stale = run(stale_at, "stale", state)
        state = stale["state"]
        repeat = run(beat + deadman.STALE_AFTER_S + 200, "repeat", state)
        state = repeat["state"]
        cold = run(beat + deadman.STALE_AFTER_S + 400, "after_restart", {})
        restarted = run(beat + deadman.STALE_AFTER_S + 500, "self_restart",
                        cold["state"])
        # a governor that restarted by itself: a fresh beat, then the rule
        case.tracker.comment(HEARTBEAT_TICKET,
                             deadman.heartbeat_body(beat + 1000),
                             "bvh:heartbeat:%.3f" % (beat + 1000))
        case.tracker.reload()
        after_beat = run(beat + 1200, "fresh_beat", restarted["state"])
        # the page channel is also the governor's (its beat tick pages a release
        # change), so the rule's pages are counted by the keys the rule made
        rule_keys = [one["page"].get("key") for one in runs
                     if isinstance(one.get("page"), dict) and one["page"].get("key")]
        pages = len([one for one in case.page_comments()
                     if one.get("key") in rule_keys])
        report.update({
            "beat_epoch": beat,
            "first_page_after_s": round(stale_at - beat, 3),
            "within_window_plus_interval": (stale_at - beat)
            <= deadman.STALE_AFTER_S + rule["schedule"]["every_s"],
            "pages_delivered": pages, "runs": runs,
            "self_restart_paged": after_beat["decision"].get("page")})
        passed = (report["within_window_plus_interval"] and pages == 1
                  and healthy["decision"].get("page") is None
                  and repeat["page"] and repeat["page"].get("skipped")
                  and cold["page"] and cold["page"].get("skipped")
                  and after_beat["decision"].get("page") is None)
        if not passed:
            report["failures"] = ["the rule's own numbers did not hold"]
        return report, passed
    finally:
        case.close()


class _Comments:
    """The heartbeat issue's comments, as the rule's reader wants them."""

    def __init__(self, case, ticket=HEARTBEAT_TICKET):
        self.case = case
        self.ticket = ticket

    def __iter__(self):
        for one in self.case.comments(self.ticket):
            yield _Comment(one["id"], one["body"], one["at"])


class _Comment:
    def __init__(self, comment_id, body, at):
        self.comment_id = comment_id
        self.body = body
        self.at = at


def _deliver(case):
    def call(payload):
        case.tracker.reload()
        answer = case.tracker.comment(TICKET, payload["body"], payload["key"])
        return {"comment_id": answer.remote_id,
                "body_sha256": hashlib.sha256(
                    payload["body"].encode("utf-8")).hexdigest()}
    return call


def _known(case):
    """The tracker's own look-up: a page key it already holds, or None."""
    import interfaces as ifc

    def call(key):
        case.tracker.reload()
        try:
            found = case.tracker.lookup_by_key(key)
        except ifc.InterfaceRefused:
            return None
        return {"remote_id": found.remote_id, "kind": found.kind}
    return call


def _read_back(case):
    def call(comment_id):
        case.tracker.reload()
        for one in case.comments():
            if one["id"] == comment_id:
                return {"id": one["id"], "body_sha256": hashlib.sha256(
                    str(one["body"]).encode("utf-8")).hexdigest()}
        return {}
    return call


# -- (d) the three page types, each exactly once ---------------------------
def pages_case(root, seed, ticks, machine=False):
    """Dead-man, missed progress and an open scan incident, once each."""
    case = Case(root, "pages", targets=_targets(["lane-a"]), machine=machine)
    report = {"case": "pages", "seed": seed}
    failures = []
    try:
        first = case.tick()
        if not _ok(case, first):
            failures.append("the first tick did not complete")
        lane = "s7b2/lane-a"
        sid = case.session_of(lane)
        report["session"] = sid
        # STO-4: an incident holds *its own* lane (dispatch there is refused),
        # so the scan incident is another lane's — the stall stays this one's
        _open_incident(case, "s7b2/scan-lane")
        aged = int((time.time() - 900) * 1000)
        _age(case, sid, aged)
        for _ in range(3):
            case.tick()
        kinds = _page_kinds(case)
        report["after_three_ticks"] = kinds
        # a restart of the governor is a new process each tick: two more ticks
        for _ in range(2):
            case.tick()
        again = _page_kinds(case)
        report["after_five_ticks"] = again
        report["counts"] = {kind: len([one for one in case.page_comments()
                                       if kind in str(one["body"] or "")
                                       or kind in str(one.get("key") or "")])
                            for kind in ("open_incident", "missed_progress")}
        if not report["counts"]["open_incident"] == 1:
            failures.append("the open-incident page was not exactly once (%s)"
                            % report["counts"]["open_incident"])
        if not report["counts"]["missed_progress"] >= 1:
            failures.append("no missed-progress page")
        if len([one for one in case.page_comments()
                if "missed_progress" in str(one["body"] or "")
                or "missed_progress" in str(one.get("key") or "")]) > 1:
            failures.append("the missed-progress page was sent twice")
        if failures:
            report["failures"] = failures
        return report, not failures
    finally:
        case.close()


def _open_incident(case, lane):
    import incidents
    return incidents.open_incident(str(case.root), lane, "smoke-scan",
                                   ["secret-engine/v1"], at=None)


def _page_kinds(case):
    out = []
    for one in case.page_comments():
        text = str(one["body"] or "") + " " + str(one.get("key") or "")
        for kind in ("open_incident", "missed_progress", "governor_stale",
                     "governor_unknown", "release_changed", "ticket_unreadable",
                     "session_gone"):
            if kind in text:
                out.append(kind)
    return out


# -- the runner ------------------------------------------------------------
CASES = {"floor": floor, "stall": stall, "deadman": deadman_case,
         "pages": pages_case}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="smoke_s7b2")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--count", type=int, default=14,
                        help="ticks per case")
    parser.add_argument("--root", default=None,
                        help="the scratch folder the cases live under")
    parser.add_argument("--cases", default="floor,stall,deadman,pages")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root or os.path.join(os.environ.get("TEMP") or ".",
                                          "s7b2-smoke"))
    root.mkdir(parents=True, exist_ok=True)
    wanted = [one.strip() for one in args.cases.split(",") if one.strip()]
    results, failed = {}, 0
    for name in wanted:
        started = time.perf_counter()
        try:
            report, passed = CASES[name](root, args.seed, args.count)
        except Exception as exc:               # noqa: BLE001 - a case's own fault
            report, passed = {"case": name, "error": "%s: %s"
                              % (type(exc).__name__, str(exc)[:400])}, False
        report["seconds"] = round(time.perf_counter() - started, 1)
        report["passed"] = bool(passed)
        results[name] = report
        if not passed:
            failed += 1
        if not args.json:
            print(_line(name, report), flush=True)
    (root / "smoke-report.json").write_text(
        json.dumps(results, indent=2, sort_keys=True, default=str),
        encoding="utf-8")
    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True, default=str))
    return 1 if failed else 0


def _line(name, report):
    if report.get("error"):
        return "%-8s ERROR %s" % (name, report["error"])
    if name == "floor":
        return ("%-8s %s ticks=%s floor_held=%s/%s longest_idle_run=%s "
                "idle=%s lanes_started=%s %ss"
                % (name, "PASS" if report["passed"] else "FAIL",
                   report["ticks"], report["floor_ticks_held"],
                   report["ready_ticks"], report["longest_idle_run"],
                   report["idle_ticks"], report["lanes_that_started"],
                   report["seconds"]))
    if name == "stall":
        return ("%-8s %s missed_progress=%s resumed=%s passing=%s permanent=%s "
                "watch=%s %ss"
                % (name, "PASS" if report["passed"] else "FAIL",
                   report.get("missed_progress_pages"),
                   report.get("resumed"),
                   report.get("passing_error"), report.get("permanent_error"),
                   report.get("watch"), report["seconds"]))
    if name == "deadman":
        return ("%-8s %s first_page_after_s=%s pages=%s window_ok=%s "
                "self_restart_paged=%s %ss"
                % (name, "PASS" if report["passed"] else "FAIL",
                   report.get("first_page_after_s"),
                   report.get("pages_delivered"),
                   report.get("within_window_plus_interval"),
                   report.get("self_restart_paged"), report["seconds"]))
    if name == "pages":
        return ("%-8s %s counts=%s %ss"
                % (name, "PASS" if report["passed"] else "FAIL",
                   report.get("counts"), report["seconds"]))
    return "%-8s %s" % (name, report["passed"])


if __name__ == "__main__":
    sys.exit(main())
