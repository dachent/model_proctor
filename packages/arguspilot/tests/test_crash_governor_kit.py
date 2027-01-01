#!/usr/bin/env python3
"""test_crash_governor_kit — the ONE crash fixture: the shipped governor, killed.

The clause these nodes answer (plan R24, LED-2, LED-4): *the governor is killed
after each kind of remote write and before its result row; after the restart one
remote object and one completed row exist, and a landed batch is attributed.*
The readers' three objections to the nodes this replaces, and what is different
here, one at a time:

* **the killed process is the governor.** `start()` runs the shipped command —
  `gov/tick.py --config <file> --once`, its argv built by `core/py_start.py`
  (STO-1[4]) — in a child process of its own. The child records its own pid in a
  file as its first act (the launcher), and the kill names that pid; nothing of
  the write's sequence is played by this module.
* **the doubles live in the parent and survive.** The tracker is the file
  tracker the shipped `fake` family reads (`fake_tracker`, `tests/
  durable_tracker.py`) and the code host the platform double's own state file
  (`fake_code_host`, `tests/platform_double.py`) — both written by the child,
  both read here after it is dead. The objects are on the far side of the
  process, so a kill cannot take them with it.
* **objects are counted, not keys.** `objects(key)` lists the remote objects the
  far side holds under one intent key (a comment is one object with its own id;
  a pull request is one object with its own number), and `taken()` is the far
  side's own write counter. A host that answers a second write for one key with
  the first object still shows two writes in `taken()`, and a code host that
  allocates a new number shows two objects.

The kill is aimed at the window the product itself opens: the shipped file
tracker saves the comment and then holds its reply for `delay` seconds
(`durable_tracker.JsonTracker.reply_delay_s`), so at the kill the object is on
the far side and the ledger's row is the claim's placeholder — an intent in
`WRITTEN`, a result row `OUTCOME_UNKNOWN`, `written_at` and `confirmed_at`
empty. That is "after the write, before the receipt", by the store's own words,
not by a scheduled moment in this module.

Every path below is the shipped one: the write is `gov/pages.page` ->
`remote_writes.RemoteWriter.send` through the outbound gate, and the settle is
`gov/wiring.settle_writes` inside the tick's own dispatch. No test starts a
governor in its own process, and none calls `reconcile` itself.

Stdlib only, Python 3.10.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _PKG / "gov",
              _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402

#: The shipped command: the tick's own entry point, never a copy of it.
TICK = _PKG / "gov" / "tick.py"

#: How long the platform holds its reply to a write. The kill happens inside
#: this window; the wait for the object is a poll, so the window only has to be
#: longer than one poll and the parent's own work.
DELAY = 8.0

#: The seats table the smoke hands a governor: one route, one model. A seat
#: that cannot be judged names itself in the report and starts nothing; it never
#: stands in the way of the write and the settle these nodes read.
SEAT = {"seats": {"orchestrator": {"model_scoped": False,
                                   "routes": [{"model": "fake/one"}]}}}

#: The launcher: its own pid into the file it is given, then the shipped tick's
#: own `main`. The pid is what the kill names, so the process the parent kills is
#: the process the governor runs in.
LAUNCHER = '''"""the launcher: its own pid, then the shipped tick's main()."""
import os
import sys
sys.path[:0] = %(paths)r
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
import tick
raise SystemExit(tick.main(sys.argv[2:]))
'''

PATHS = [str(_PKG / "gov"), str(_REPO / "core"), str(_REPO / "core" / "tests"),
         str(_PKG), str(_HERE)]

#: The platform double's own commits: a branch of it stands at one of these, and
#: a pull request needs a head the base does not already hold.
HOST_BASE = platform_double.BASE_SHA
HOST_HEAD = platform_double.HEAD_SHA

#: The process the residue's lease names: a governor that was killed inside its
#: write, so the store's own death test lets the restart's lookup through
#: (LED-4 R24; `RemoteWriter.holding`).
DEAD = ifc.ProcessIdentity(pid=999999, created_at="134427200000000000")

#: The kinds whose object stands on the code host (`remote_writes.CODE_HOST_KINDS`),
#: read from the product rather than written out a second time.
HOST_KINDS = tuple(sorted(remote_writes.CODE_HOST_KINDS))


def _drain(stream, sink):
    try:
        for line in stream:
            sink.append(line)
    except (OSError, ValueError):
        pass


def _close(proc):
    for name in ("stdout", "stderr", "stdin"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def wait_for(predicate, timeout, interval=0.01):
    """True when the predicate holds within `timeout`; a poll, never a sleep."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class World(object):
    """One temporary governor root whose far side outlives the governor.

    The store, the release and its authorization are `gov_kit.Roots`' (the
    kit's shipped start-up path); the tracker and the code host are files here,
    named to the child by the `fake` family's own keys (`fake_tracker`,
    `fake_code_host`), so both processes read one world and the parent keeps
    reading it after the child is dead.
    """

    def __init__(self, delay=DELAY, project_owner=None, tracker_kind=None):
        self.roots = gov_kit.Roots()
        self.tmp = Path(self.roots.tmp)
        self.db = Path(self.roots.db)
        self.tracker_path = self.tmp / "tracker.json"
        self.host_path = self.tmp / "platform.json"
        self.pid_path = self.tmp / "child.pid"
        self.launcher = self.tmp / "launcher.py"
        self.config_path = Path(self.roots.gov) / "config.json"
        self.lock_path = self.tmp / "versions.lock.json"
        self.delay = float(delay)
        self.project_owner = project_owner
        self.tracker_kind = tracker_kind
        self.lane = "s1/crash"
        self.run = None
        self.runs = []
        self.saved_release = None
        self.tracker = durable_tracker.JsonTracker(self.tracker_path)
        self.roots.migrated_store().close()
        self.target = dict(gov_kit.TARGET, key="t-crash", lane=self.lane)
        gov_kit.seed_plans(str(self.db), self.tracker, [self.target])
        platform_double.save(platform_double.platform(), self.host_path)
        self.launcher.write_text(LAUNCHER % {"paths": PATHS}, encoding="utf-8")
        self.write_config()

    # -- the world -------------------------------------------------------
    def write_config(self):
        """The configuration the shipped command is given: the file, one read."""
        gov_kit.machine_env(self.tmp)
        gov_kit.machine_lock(self.tmp, lock=self.lock_path)
        targets = [dict(self.target)]
        project = gov_kit.project_for_board(targets, prefix="PROJ")
        if self.project_owner:
            project["tracker"]["owner"] = str(self.project_owner)
        if self.tracker_kind:
            project["tracker"]["kind"] = str(self.tracker_kind)
        body = self.roots.config(
            targets=targets, roster=["fake/one"], lock=str(self.lock_path),
            seats=SEAT, fake_tracker=str(self.tracker_path),
            fake_code_host=str(self.host_path),
            repo_checkout=str(self.roots.checkout()[0]),
            project=project)
        body["page_ticket"] = adapter_doubles.TICKET
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body

    def config_body(self):
        """The configuration the shipped command reads, as a document."""
        return dict(getattr(self, "body", None) or self.write_config())

    def arm_hold(self, seconds=None):
        """The platform's reply hold: the window the kill is aimed at."""
        durable_tracker.delay_path(self.tracker_path).write_text(
            json.dumps({"seconds": float(self.delay if seconds is None
                                        else seconds)}), encoding="utf-8")

    def release_hold(self):
        path = durable_tracker.delay_path(self.tracker_path)
        if path.exists():
            path.unlink()
        path = Path(platform_double.delay_path(self.host_path))
        if path.exists():
            path.unlink()

    def change_release(self, text=None):
        """One release file differs from its manifest: the tick pages for it."""
        target = Path(self.roots.release) / "gov" / "tick.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        self.saved_release = target.read_text(encoding="utf-8")
        target.write_text(text or "changed by the crash fixture\n",
                          encoding="utf-8")

    def restore_release(self):
        """The release matches its manifest again: the next tick is not stopped."""
        if self.saved_release is None:
            return
        target = Path(self.roots.release) / "gov" / "tick.py"
        target.write_text(self.saved_release, encoding="utf-8")
        self.saved_release = None

    # -- the shipped command, as a process -------------------------------
    def command(self, once=True):
        """The command line of one governor child, by its definition (STO-1[4])."""
        import py_start
        return py_start.start(sys.executable, self.launcher,
                              [str(self.pid_path), "--config",
                               str(self.config_path)]
                              + (["--once"] if once else []))

    def start(self, once=True, timeout=180):
        """One governor child, spawned; its pipes drained (a big line blocks one)."""
        if self.pid_path.exists():
            self.pid_path.unlink()
        proc = subprocess.Popen(
            self.command(once), env=gov_kit.child_env(temp=self.tmp),
            cwd=str(self.tmp), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        proc.out_lines, proc.err_lines = [], []
        for stream, sink in ((proc.stdout, proc.out_lines),
                             (proc.stderr, proc.err_lines)):
            threading.Thread(target=_drain, args=(stream, sink),
                             daemon=True).start()
        proc.pid_recorded = None
        proc.started_at = time.monotonic()
        if not wait_for(lambda: self.pid_path.exists()
                        and self.pid_path.read_text(encoding="utf-8").strip(),
                        timeout):
            raise AssertionError("the governor child recorded no pid; stderr: %s"
                                 % ("".join(proc.err_lines)[-1500:],))
        proc.pid_recorded = int(
            self.pid_path.read_text(encoding="utf-8").strip())
        self.run = proc
        self.runs.append(proc)
        return proc

    def finish(self, proc, timeout=240):
        """Let one child run to its end; its last JSON line is the report."""
        proc.wait(timeout=timeout)
        _close(proc)
        return {"returncode": proc.returncode,
                "stdout": "".join(getattr(proc, "out_lines", [])),
                "stderr": "".join(getattr(proc, "err_lines", [])),
                "report": last_json("".join(getattr(proc, "out_lines", [])))}

    def tick_once(self, timeout=240):
        """One child, run to completion: the restart's tick, as shipped."""
        return self.finish(self.start(once=True), timeout=timeout)

    def kill(self, proc=None):
        """Kill the child by the pid it recorded; the whole run's exit is read."""
        proc = proc or self.run
        pid = int(proc.pid_recorded)
        assert pid == proc.pid, (
            "the recorded pid %r is not the child's own %r" % (pid, proc.pid))
        os.kill(pid, 15)
        proc.wait(timeout=60)
        _close(proc)
        return {"pid": pid, "returncode": proc.returncode,
                "seconds": round(time.monotonic() - proc.started_at, 3),
                "stderr": "".join(getattr(proc, "err_lines", []))[-1500:]}

    # -- what the far side holds -----------------------------------------
    def owner_comment(self, body, *, author, comment_id="own-1"):
        """One owner's act on the ticket, held by the platform (the double's act).

        The owner's words are the platform's to hold, never the governor's to
        post: this writes the far side's own file, the way a person's comment
        arrives on a tracker.
        """
        ticket = adapter_doubles.TICKET
        self.tracker.reload()
        self.tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), str(author), "2026-12-24T00:00:00",
                        body=str(body), key=None))
        self.tracker._save()
        return str(comment_id)

    def tracker_rows(self):
        """Every comment row the far side holds, read fresh from its file."""
        self.tracker.reload()
        return self.tracker.all_rows()

    def objects(self, key):
        """The remote objects under one intent key: their own ids, one per write."""
        found = []
        for row in self.tracker_rows():
            if row.get("key") == key:
                found.append(row["id"])
        self.tracker.reload()
        plan = self.tracker.plans.get(adapter_doubles.TICKET)
        if key in self.tracker.keys and not found:
            one = self.tracker.keys[key]
            if getattr(one, "kind", None) in ("plan", "transition", "field"):
                found.append("%s:%s" % (one.kind, one.remote_id))
        return found

    def taken(self):
        """The far side's own count of the writes it took (its comment sequence)."""
        body = json.loads(self.tracker_path.read_text(encoding="utf-8"))
        return int(body.get("comment_seq") or 0)

    def host_state(self):
        """The code host's far side, read fresh from the platform double's file."""
        return platform_double.load(self.host_path)

    def object_of(self, kind, key):
        """The remote object(s) the far side holds for one kind and one key.

        One id per object the platform actually has: a comment's id, a plan's
        version, a field's value, a ticket's state, a branch's head, a pull
        request's number and its state, or the check runs the bar's approval is
        (by id). Nothing here reads the intent key as an object.
        """
        if kind in ("comment", "prompt", "page", "anchor_post"):
            return [row["id"] for row in self.tracker_rows()
                    if row.get("key") == key]
        self.tracker.reload()
        ticket = adapter_doubles.TICKET
        if kind == "plan_publish":
            plan = self.tracker.plans.get(ticket)
            return [] if plan is None else ["%s@%s" % (plan.locator, plan.version)]
        if kind == "field_write":
            value = self.tracker.fields.get((ticket, "assignment"))
            return [] if not value else ["field:%s@%s"
                                         % (value.get("value"),
                                            value.get("version"))]
        if kind == "status_write":
            ticket_row = self.tracker.tickets.get(ticket)
            return [] if ticket_row is None else [ticket_row.state]
        state = self.host_state()
        if kind == "push":
            branch = key[len(remote_writes.PUSH_KEY):]
            return [] if branch not in state.branches else [state.branches[branch]]
        if kind in ("pr_open", "pr_merge"):
            rows = [one for one in state.prs.values()
                    if key in "%s\n%s" % (one.get("title") or "",
                                          one.get("body") or "")]
            return [str(one["number"]) for one in rows]
        if kind == "approval":
            head = None
            for one in state.prs.values():
                head = one["head"]
            rows = [one for one in state.checks.get(head or "", ())
                    if key in str((one.get("output") or {}).get("summary") or "")]
            return [str(one["id"]) for one in rows]
        raise LookupError("%r has no object here" % (kind,))

    def pull_request_state(self, number):
        """The state the far side states for one pull request (its own word)."""
        one = self.host_state().prs.get(int(number))
        return None if one is None else str(one.get("state") or "")

    def settle_by_ticks(self, tries=6):
        """The shipped tick, as many times as the sweep's bound needs.

        `gov/wiring.SETTLE_PER_TICK` looks at a bounded number of open intents
        per tick, so the whole set takes several ticks; every tick is a child
        process of the shipped command, and its body is kept.
        """
        settled, reports = {}, []
        for _attempt in range(tries):
            note = self.tick_once()
            reports.append(note)
            body = self.settled_writes(note["report"])
            for one in body.get("settled") or ():
                settled[one.get("key")] = one
            if body.get("state") == "nothing_open":
                break
        return settled, reports

    # -- the ledger -------------------------------------------------------
    def connect(self):
        conn = sqlite3.connect(str(self.db), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def rows(self, sql, args=()):
        conn = self.connect()
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def intents(self):
        return self.rows("SELECT * FROM remote_write_intents ORDER BY rowid")

    def results(self):
        return self.rows("SELECT * FROM remote_write_results ORDER BY rowid")

    def result_of(self, intent_id):
        rows = self.rows("SELECT * FROM remote_write_results WHERE intent_id=?",
                         (intent_id,))
        return rows[0] if rows else None

    def intent_of(self, key):
        rows = self.rows("SELECT * FROM remote_write_intents WHERE key=?",
                         (key,))
        return rows[0] if rows else None

    def open_intents(self, key=None):
        sql = ("SELECT * FROM remote_write_intents WHERE state IN "
               "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')")
        args = ()
        if key is not None:
            sql += " AND key=?"
            args = (key,)
        return self.rows(sql + " ORDER BY rowid", args)

    def settled_writes(self, report):
        return ((report or {}).get("dispatch") or {}).get("settled_writes") or {}

    # -- one crash, aimed at one write -----------------------------------
    def prepare(self, kinds):
        """The residue of a killed writer for each kind: intent, attempt, object.

        Every step is the product's own — `RemoteWriter.begin`, `claim`, and the
        adapter call the kind's component makes — and what is *not* run is the
        ledger's receipt, which is the write a kill interrupts. The lease names a
        dead process, as a governor killed inside its write leaves it.
        """
        import tick
        governor = tick.Governor(self.config_body())
        made = {}
        try:
            writer = governor.writer()
            lease = governor.leases().acquire_remote_write(
                str(governor.repo), "governor/%d/%s/holder"
                % (DEAD.pid, DEAD.created_at), (DEAD,), 900)
            for kind in kinds:
                plan = residue(governor, kind, key_for(kind))
                adapter = (governor.tracker if plan["role"] == "tracker"
                           else governor.code_host)
                intent, mode, _result = writer.begin(
                    adapter, kind, plan["target"], body=plan["body"],
                    key=plan["key"], **plan["options"])
                if mode != "new":
                    raise AssertionError("%s: the key was already %r"
                                         % (kind, mode))
                writer.claim(intent, lease)
                plan["call"](adapter, intent.key)
                stored = writer.intent(intent.intent_id)
                if stored.state != "WRITTEN":
                    raise AssertionError("%s: the attempt is %r, not WRITTEN"
                                         % (kind, stored.state))
                made[kind] = {"key": intent.key, "intent": intent.intent_id,
                              "target": plan["target"], "state": stored.state}
        finally:
            governor.close()
        return made

    def kill_after_a_write(self, *, why="the write", kind=None, timeout=180):
        """Kill the child between its remote write and the ledger's receipt.

        The window is the product's own: the far side saved the object and has
        not answered yet. The object is read from the far side and the receipt
        from the store, so both facts are established before the kill, not
        inferred from the clock.
        """
        proc = self.start(once=True)
        seen = {}

        def landed():
            for one in self.open_intents():
                if one["state"] != "WRITTEN":
                    continue
                if kind is not None and one["kind"] != kind:
                    continue
                if not [row for row in self.tracker_rows()
                        if row.get("key") == one["key"]]:
                    continue
                seen.update(one)
                return True
            return False

        if not wait_for(landed, timeout):
            note = self.finish(proc, timeout=60)
            raise AssertionError(
                "%s: no write landed before the governor finished; %s"
                % (why, json.dumps({"rc": note["returncode"],
                                    "report": note["report"],
                                    "stderr": note["stderr"][-800:]})[:2000]))
        key = seen["key"]
        receipt = self.result_of(seen["intent_id"]) or {}
        killed = self.kill(proc)
        self.release_hold()
        self.restore_release()
        return {"key": key, "intent_id": seen["intent_id"],
                "state_at_kill": seen["state"], "receipt_at_kill": receipt,
                "object_at_kill": [row for row in self.tracker_rows()
                                   if row.get("key") == key],
                "taken_at_kill": self.taken(), "killed": killed}

    def restart_and_settle(self):
        """The restart, on the same state: one tick, its settled-writes body."""
        note = self.tick_once()
        return note

    def close(self):
        for proc in self.runs:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=30)
                except (OSError, subprocess.SubprocessError):
                    pass
            _close(proc)
        self.roots.close()


def last_json(text):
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


# -- the residue one kind leaves ------------------------------------------
def key_for(kind, ticket=None):
    """The intent key a kind's own component gives it, or one of its family.

    A key's own family decides which side its object stands on
    (`remote_writes.side_of`), so the residue uses the families the product
    uses: `bvh:push:<branch>` names its branch, `bvh:pr-open:`/`bvh:merge:`
    their pull request, and the bar's approval key is the one its grammar parses.
    """
    stem = "0123456789abcdef"
    if kind == "push":
        return remote_writes.PUSH_KEY + "s1/crash-push"
    if kind == "pr_open":
        return "bvh:pr-open:" + stem
    if kind == "pr_merge":
        return "bvh:merge:" + stem
    return "bvh:crash-%s:%s" % (kind, stem)


def residue(governor, kind, key):
    """One kind's write, as the killed writer's: the adapter call and its shapes.

    The call is the one the kind's own component makes of its adapter — the
    comment, plan, field, transition, branch, pull request, merge or approval —
    so the object on the far side is the product's own shape. `key` is the key
    the writer is given; a kind whose key is its own grammar (the bar's approval)
    answers the one it must be written under.
    """
    import approval
    ticket = adapter_doubles.TICKET
    out = {"role": "tracker", "target": ticket, "body": "a note",
           "options": {}, "key": key}
    if kind in ("comment", "prompt", "page", "anchor_post"):
        out["call"] = lambda adapter, k: adapter.comment(
            ticket, remote_writes.body_with_key("a note", k), k)
    elif kind == "plan_publish":
        current = governor.tracker.read_plan(ticket)
        out["options"] = {"expected_version": current.version}
        out["call"] = lambda adapter, k, version=current.version: \
            adapter.publish_plan(
                ticket, ifc.PlanView(locator="comment:1", digest="d" * 64,
                                     version="v1"), version, k)
    elif kind == "field_write":
        version = governor.tracker.read_field(ticket, "assignment").version
        out["options"] = {"expected_version": version,
                          "key_placement": "field:assignment"}
        out["call"] = lambda adapter, k, v=version: adapter.set_field(
            ticket, "assignment", "a note", v, k)
    elif kind == "status_write":
        out["call"] = lambda adapter, k: adapter.transition(ticket, "VERIFY",
                                                            "t-1", k)
    elif kind == "push":
        out.update({"role": "code_host", "target": "s1/crash-push",
                    "body": HOST_HEAD})
        out["call"] = lambda adapter, k: adapter.create_branch(
            "s1/crash-push", HOST_HEAD, k)
    elif kind == "pr_open":
        out.update({"role": "code_host", "target": "the pr"})
        governor.code_host.create_branch("s1/crash-pr", HOST_HEAD,
                                         remote_writes.PUSH_KEY + "s1/crash-pr")
        out["call"] = lambda adapter, k: adapter.open_pr(
            "s1/crash-pr", platform_double.BASE_BRANCH, "a title",
            remote_writes.body_with_key("a body", k), k)
    elif kind in ("pr_merge", "approval"):
        out["role"] = "code_host"
        # its own base: a merge moves the base branch to the head, and a second
        # pull request between the same two commits is no pull request at all
        base = "integration/crash-%s" % (kind,)
        governor.code_host.create_branch(base, HOST_BASE,
                                         remote_writes.PUSH_KEY + base)
        branch = "s1/crash-%s-head" % (kind,)
        governor.code_host.create_branch(branch, HOST_HEAD,
                                         remote_writes.PUSH_KEY + branch)
        number = governor.code_host.open_pr(
            branch, base, "a title",
            remote_writes.body_with_key("a body",
                                        key if kind == "pr_merge"
                                        else "bvh:pr-open:%s-feed" % (kind,)),
            "bvh:pr-open:%s-feed" % (kind,))
        view = governor.code_host.pr_state(number)
        out["target"] = str(number)
        if kind == "pr_merge":
            out["body"] = "a merge"
            out["call"] = lambda adapter, k, n=number, v=view: adapter.merge(
                n, v.head_sha, v.base_sha,
                remote_writes.body_with_key("a merge", k), k)
        else:
            out["key"] = approval.key_for(int(number), view.head_sha)
            out["body"] = approval.fact(int(number), view.head_sha,
                                        approval.APPROVED)
            out["call"] = lambda adapter, k, n=number, v=view: adapter.approve(
                n, v.head_sha, k)
    elif kind == "custody_export":
        raise LookupError("custody_export: the governor holds no custody adapter")
    else:
        raise LookupError("%r has no residue here" % (kind,))
    return out
