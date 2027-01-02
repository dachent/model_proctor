#!/usr/bin/env python3
"""GOV-4: a lane's helper outlives the shell the host ended, and its id says so.

The host's cancel answered `cancelled`, the session read back idle with an empty
queue, and the lane's helper ran on: the host ends only the outermost shell, so
its children have no living parent and no chain from the host leads to them. The
stop would have closed as quiet.

What identifies them: the host gives every command it starts
`KIMI_CODE_SESSION_ID` with the session's id, and the children inherit it. This
file drives the shipped tick with a real process family of its own — `cmd.exe`
between, killed, so the chain is broken — carrying the lane's id, and two
families that must live on: one carrying another session's id, one carrying no
id at all.

  * the first pass names the process it found (by pid), and ends nothing;
  * a later pass, after the host's cancel, ends it by pid and creation time;
  * a governor that dies between two passes loses nothing and repeats nothing;
  * a process this login owns whose environment cannot be read is counted, named
    and holds the stop: never silently dropped;
  * a HOLD on the action `stop` ends it likewise.

Red before: no pass reads a session's own processes, so the row names none, the
leaf survives a stop that closed as `closed`/quiet, and the hold's second tick
reports the lane stopped with the helper still running.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_stop_env.py" -v
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import test_gov_upkeep as upkeep_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import stop  # noqa: E402

LANE = "s7a/lane-a"
#: one per test process: a stop reads the whole machine, and two runs of this
#: file side by side must not end each other's helpers
SID = "session_stop_%d" % os.getpid()
ELSEWHERE = "session_elsewhere"
#: The leaf the family leaves behind: it writes its own pid and outlives the
#: shell that started it.
LEAF = ("import os, sys, time\n"
        "f = sys.argv[1]\n"
        "open(f, 'w').write(str(os.getpid()))\n"
        "time.sleep(600)\n")


def kill(pid):
    """End this pid and its tree; a pid already gone answers the same."""
    _taskkill(pid, tree=True)


def kill_only(pid):
    """End this pid alone, leaving its children — the broken chain's middle."""
    _taskkill(pid, tree=False)


def _taskkill(pid, tree):
    argv = ["taskkill", "/F"] + (["/T"] if tree else []) + ["/PID", str(pid)]
    try:
        subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


def running(pid):
    """Is this pid running? The store's own reading, unreadable counted as up."""
    import lease_store
    return lease_store._running(pid) is not False


def stop_rows(conn, episode=None):
    """Every stop row's payload, newest first; one episode's when named."""
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC").fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        if episode is not None and body.get("episode") != episode:
            continue
        out.append(body)
    return out


def env_pids(rows):
    """The pids the rows name as carrying one of the tree's session ids."""
    return [int(one["pid"]) for row in rows
            for one in row.get("survivors") or ()
            if isinstance(one, dict) and one.get("kind") == "env_session"]


def ended_pids(rows):
    """The pids the rows name as ended by their id."""
    return [int(one["pid"]) for row in rows
            for one in row.get("processes_ended") or ()
            if isinstance(one, dict) and "pid" in one]


class Base(GovCase):
    """The upkeep suite's own steps, bound by name (no base outside this file)."""

    lane_with_a_queue = upkeep_tests.Base.lane_with_a_queue
    until_closed = upkeep_tests.Base.until_closed
    cancel = upkeep_tests.Base.cancel
    answer = upkeep_tests.Base.answer
    queued = upkeep_tests.Base.queued

    def family(self, session_id, name):
        """One broken chain: `cmd.exe` between, killed; its leaf left running.

        The leaf is started by the shell, the shell is killed, and the leaf is
        still there with no living parent — the shape the host's cancel left
        behind. `session_id` is what the family carries in the one variable; a
        family with no id has the variable removed.
        """
        script = Path(self.roots.tmp) / ("leaf_%s.py" % name)
        script.write_text(LEAF, encoding="utf-8", newline="\n")
        marker = Path(self.roots.tmp) / ("leaf_%s.pid" % name)
        env = {key: value for key, value in os.environ.items()
               if key != "KIMI_CODE_SESSION_ID"}
        if session_id is not None:
            env["KIMI_CODE_SESSION_ID"] = str(session_id)
        shell = subprocess.Popen(
            [os.environ.get("COMSPEC", "cmd.exe"), "/c", sys.executable,
             str(script), str(marker)], env=env)

        def stop_shell():
            if shell.poll() is None:
                shell.kill()

        self.addCleanup(stop_shell)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if marker.is_file() and marker.read_text().strip():
                break
            time.sleep(0.05)
        self.assertTrue(marker.is_file() and marker.read_text().strip(),
                        "the family's leaf never started")
        leaf = int(marker.read_text().strip())
        self.addCleanup(kill, leaf)
        self.assertTrue(running(leaf), "the family's leaf is not running")
        # the middle one: killed, so nothing that runs reaches the leaf
        kill_only(shell.pid)
        shell.wait(timeout=30)
        self.assertTrue(running(leaf),
                        "the leaf did not outlive the shell it was started by")
        return leaf


class SessionWork(Base):
    def test_the_session_s_own_work_is_named_then_ended_by_its_id(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, sid=SID,
                                     queued=False)
        # the session itself is quiet: this is about the process, not the turn
        governor.host.fake.finish(sid)
        leaf = self.family(sid, "lane")
        elsewhere = self.family(ELSEWHERE, "elsewhere")
        plain = self.family(None, "plain")
        request = self.cancel(governor, request_id="stop-env-1")
        self.tick(governor)
        first = stop_rows(self.conn)[0]
        self.assertIn(leaf, env_pids([first]),
                      "no pass names the process carrying the lane's own id "
                      "(%s): the stop read a helper it could not see" % (leaf,))
        self.assertEqual(first.get("state"), "open",
                         "the stop closed with the lane's own helper still "
                         "running: %r" % (first,))
        self.assertEqual(first.get("stepped"), "abort", first)
        self.assertTrue(running(leaf),
                        "the first pass ended the session's own work; it is "
                        "ended after the host's cancel, never on that pass")
        self.assertNotIn(elsewhere, env_pids([first]),
                         "another session's process was named as the lane's")
        self.assertNotIn(plain, env_pids([first]),
                         "a process carrying no id was named as the lane's")
        self.until_closed(governor, seconds=90.0)
        final = stop_rows(self.conn)[0]
        self.assertEqual(final.get("state"), "closed", final)
        self.assertTrue((final.get("proven") or {}).get("quiet"), final)
        self.assertFalse(running(leaf),
                         "the session's own helper survived the stop: %r"
                         % (final,))
        ended = ended_pids(stop_rows(self.conn, "cancel:stop-env-1"))
        self.assertIn(leaf, ended,
                      "the row does not name the process it ended: %s" % (ended,))
        self.assertTrue(running(elsewhere),
                        "a process carrying another session's id was ended")
        self.assertTrue(running(plain),
                        "a process carrying no session id was ended")
        self.assertTrue(self.answer(governor, request).ok)

    def test_a_crash_between_two_passes_repeats_nothing_and_withdraws_nothing(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, sid=SID,
                                     queued=False)
        governor.host.fake.finish(sid)
        leaf = self.family(sid, "lane")
        request = self.cancel(governor, request_id="stop-env-2")
        self.tick(governor)
        self.assertTrue(running(leaf), "the first pass ended it")
        first = stop_rows(self.conn, "cancel:stop-env-2")
        self.assertTrue(first, "the first pass left no row")
        # the governor dies between two passes; the next one finds the row
        governor.close()
        resumed = self.governor()
        self.until_closed(resumed, seconds=90.0)
        rows = stop_rows(self.conn, "cancel:stop-env-2")
        advanced = [int(one.get("passes") or 0) for one in rows
                    if one.get("state") == "open"]
        self.assertEqual(sorted(advanced), list(range(1, len(advanced) + 1)),
                         "a pass was taken twice or skipped: %s" % (advanced,))
        ended = ended_pids(rows)
        self.assertEqual(ended.count(leaf), 1,
                         "the session's own work was ended %d times: %s"
                         % (ended.count(leaf), ended))
        final = rows[0]
        self.assertEqual(final.get("state"), "closed", final)
        self.assertTrue((final.get("proven") or {}).get("quiet"), final)
        self.assertFalse(running(leaf), "the helper survived the resumed stop")
        self.assertTrue(self.answer(resumed, request).ok)

    def test_what_cannot_be_read_is_named_and_holds_the_stop(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, sid=SID,
                                     queued=False)
        governor.host.fake.finish(sid)
        blind = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(120)"])
        self.addCleanup(lambda: (blind.kill(), blind.wait(10)))
        real = stop._carries

        def patched(pid, wanted, kernel32, ntdll):
            # this login's process, opened, and its block does not come back
            if int(pid) == blind.pid:
                return "unreadable"
            return real(pid, wanted, kernel32, ntdll)

        stop._carries = patched
        try:
            request = self.cancel(governor, request_id="stop-env-3")
            self.until_closed(governor, seconds=90.0)
        finally:
            stop._carries = real
        rows = stop_rows(self.conn, "cancel:stop-env-3")
        held = [one for row in rows for one in row.get("survivors") or ()
                if isinstance(one, dict) and one.get("kind") == "env_unreadable"]
        self.assertTrue(held,
                        "a process whose environment did not come back was "
                        "dropped silently: %s" % (rows[:1],))
        self.assertGreaterEqual(max(int(one.get("count") or 0)
                                    for one in held), 1, held)
        final = rows[0]
        self.assertEqual(final.get("state"), "given_up",
                         "a stop that could not read a process claimed quiet: "
                         "%r" % (final,))
        comments = [one for one in governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ())
            if "stop_unproven" in str(one.body)]
        self.assertTrue(comments, "the stop that could not read paged nothing")
        self.assertIn("environment could not be read",
                      "\n".join(str(one.body) for one in comments),
                      "the page does not say what could not be read: %s"
                      % ([one.body for one in comments],))
        self.assertTrue(self.answer(governor, request).ok)


class Edges(Base):
    """What the scan and the kill must not get wrong, each on real processes."""

    def start(self, code, env_name="KIMI_CODE_SESSION_ID", sid=SID, *argv):
        env = {key: value for key, value in os.environ.items()
               if key.upper() != "KIMI_CODE_SESSION_ID"}
        env[env_name] = sid
        # Python spells every name in capitals; the shell's `set` does not
        proc = subprocess.Popen([sys.executable, "-c", code, *argv], env=env)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(kill, proc.pid)
        return proc

    def pid_in(self, path):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if path.is_file() and path.read_text().strip():
                return int(path.read_text())
            time.sleep(0.05)
        self.fail("the child never wrote its pid")

    def stop_now(self):
        """One cancel pass over a host whose session is idle."""
        class Idle:
            def __getattr__(self, name):
                raise AttributeError(name)
        saved = stop.read_tree
        seen = {}

        def only_carried(host, settled, watched, verdicts, table, **kw):
            seen["left"] = [one.pid for one in kw["carried"].found]
            return []
        stop.read_tree = only_carried
        try:
            report = stop.stop(Idle(), [{"sid": SID}], steps=("tree",),
                               wait_seconds=0.0, deadline_s=0.0)
        finally:
            stop.read_tree = saved
        return report, seen["left"]

    def test_a_child_of_another_session_outlives_its_parents_end(self):
        where = Path(self.roots.tmp) / "other.pid"
        parent = self.start(
            "import os, subprocess, sys, time\n"
            "e = dict(os.environ, KIMI_CODE_SESSION_ID='session_elsewhere')\n"
            "p = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'], env=e)\n"
            "open(sys.argv[1], 'w').write(str(p.pid))\n"
            "time.sleep(60)\n", "KIMI_CODE_SESSION_ID", SID, str(where))
        child = self.pid_in(where)
        self.addCleanup(kill, child)
        report, left = self.stop_now()
        self.assertIn(parent.pid, [one["pid"] for one in
                                   report["processes_ended"]])
        self.assertEqual(left, [])
        self.assertTrue(running(child),
                        "the end of one session's process took another's child")

    def test_a_child_born_after_the_scan_is_still_seen(self):
        parent = self.start("import time; time.sleep(60)")
        real, born = stop.carrying, []

        def handing_over(*args, **kwargs):
            answer = real(*args, **kwargs)
            if not born:
                born.append(self.start("import time; time.sleep(60)"))
                kill_only(parent.pid)
                parent.wait(10)
            return answer
        stop.carrying = handing_over
        try:
            _, left = self.stop_now()
        finally:
            stop.carrying = real
        self.assertEqual(left, [born[0].pid],
                         "a child born after the scan was read as nothing left")

    def test_one_being_cleared_away_is_gone_and_a_live_one_is_not(self):
        kernel32, ntdll = stop._api()

        class NotYetSignalled:
            """The real calls, but the process's end is not announced yet."""
            def __getattr__(self, name):
                return getattr(kernel32, name)

            def WaitForSingleObject(self, *_):
                return 258

        class Blind(NotYetSignalled):
            def ReadProcessMemory(self, *_):
                return 0

        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait(30)                         # its handle keeps the number
        self.assertEqual(stop._carries(ended.pid, {b"x"}, NotYetSignalled(),
                                       ntdll), "skipped")
        live = self.start("import time; time.sleep(60)")
        self.assertEqual(stop._carries(live.pid, {b"x"}, Blind(), ntdll),
                         "unreadable")
        # an administrator can open another login's process: not ours to name
        mine, real = kernel32.GetCurrentProcess(), stop._owner
        self.assertTrue(real(mine))
        for own, theirs, answer in (
                (real(mine), b"another login", "skipped"),
                (real(mine), None, "unreadable"),
                (None, real(mine), "unreadable")):
            stop._owner = lambda handle: own if handle == mine else theirs
            try:
                self.assertEqual(stop._carries(live.pid, {b"x"}, Blind(),
                                               ntdll), answer)
            finally:
                stop._owner = real

    def test_one_just_started_is_asked_again(self):
        proc = self.start("import time; time.sleep(60)")
        real, asked = stop._carries, []

        def slow(pid, *rest):
            if int(pid) == proc.pid and len(asked) < 2:
                asked.append(pid)
                return "unreadable"
            return real(pid, *rest)
        stop._carries = slow
        try:
            answer = stop.carrying((SID,), table={proc.pid: 0})
        finally:
            stop._carries = real
        self.assertEqual(([one.pid for one in answer.found], answer.unreadable),
                         ([proc.pid], 0))

    def test_one_that_exited_after_the_scan_is_not_quiet(self):
        class Idle:
            def __getattr__(self, name):
                raise AttributeError(name)
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        found = ifc.ProcessIdentity(gone.pid, ifc.process_creation_time(gone.pid))
        gone.wait(30)
        facts = stop.read_tree(Idle(), (), {}, None, {},
                               carried=stop.Carried((found,), 1))
        self.assertEqual(facts, [{"kind": "env_session", "pid": gone.pid}],
                         "a process that may have handed over to a child was "
                         "read as nothing left")

    def test_the_name_is_read_in_any_case_and_the_value_as_written(self):
        entry = "kimi_code_session_id=%s"
        mine, other = (stop._ENV_PREFIX + SID.encode("utf-16-le"), SID.upper())
        real = stop._entries
        proc = self.start("import time; time.sleep(60)", sid="session_none")
        kernel32, ntdll = stop._api()
        deadline = time.monotonic() + 30       # a process just born is not readable
        while (stop._carries(proc.pid, {mine}, kernel32, ntdll) != "no"
               and time.monotonic() < deadline):
            time.sleep(0.05)
        try:
            for value, found in ((SID, True), (other, False),
                                 (SID + "x", False)):
                stop._entries = lambda raw, value=value: [
                    (entry % value).encode("utf-16-le")]
                answer = stop._carries(proc.pid, {mine}, kernel32, ntdll)
                self.assertEqual(answer != "no", found, (value, answer))
        finally:
            stop._entries = real
        self.assertEqual(answer, "no")


class Hold(Base):
    def test_a_hold_on_the_stop_action_ends_it_too(self):
        import grant_register
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, sid=SID,
                                     queued=False)
        governor.host.fake.finish(sid)
        leaf = self.family(sid, "lane")
        elsewhere = self.family(ELSEWHERE, "elsewhere")
        register = grant_register.AuthorityRegister(
            governor.store(), clock=lambda: "2026-12-24T10:00:00")
        register.place_hold(
            "stop", "nothing runs", "github:comment:1",
            (ifc.HoldPredicate("ticket_status", ticket_key="PROJ-1",
                               ticket_state="DONE"),))
        first = self.tick(governor)
        body = first.hold.get("stop") or {}
        self.assertEqual(body.get("not_proven"), [LANE], body)
        self.assertTrue(running(leaf),
                        "the hold's first pass ended the session's own work")
        second = self.tick(governor)
        self.assertEqual((second.hold.get("stop") or {}).get("stopped"),
                         [LANE], second.hold)
        self.assertFalse(running(leaf),
                         "a hold that stops everything left the lane's helper "
                         "running: %s"
                         % ([one.get("survivors")
                             for one in stop_rows(self.conn)],))
        self.assertTrue(running(elsewhere),
                        "the hold ended another session's process")


if __name__ == "__main__":
    unittest.main()
