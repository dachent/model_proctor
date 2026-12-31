#!/usr/bin/env python3
"""SES-1, the takeover's remainders (Part X of S4-repairs-review-7): X-1..X-5,
X-7.

The lead's clauses, one node each:

* **X-1** a session is this workspace's only when its real folder is the
  checkout or one of that repository's own worktrees: a junction, an 8.3 short
  spelling and the `\\\\?\\` prefix are read for what they name, and a sibling
  folder under the shared worktree root is another project's.
* **X-2** the reconciliation sees the whole file, and a session of another
  workspace on the same host is never a stray of ours.
* **X-3** a child's parent is found by the id the file gives, or by its name
  only when exactly one session holds that name, at any depth.
* **X-4** line numbers are checked at the entry; a refused entry stops only
  itself.
* **X-5** a stop hold sees a handover row on the first tick that took it over.
* **X-7** a file removed after the takeover reads closed, not absent.

Run: python -m unittest test_session_bootstrap_x -v
     (from packages/arguspilot/tests)
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "core" / "tests"),
              str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import session_host  # noqa: E402

OURS = "sid-ours-0001"
LANE = "s7a/lane-a"


def short_path(path):
    """The 8.3 spelling of a folder (the fixture's own volume makes one)."""
    buf = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 32768)
    if not size:
        raise AssertionError("no 8.3 spelling for %s" % (path,))
    return buf.value


def junction(link, target):
    """One directory junction (a Windows link that needs no privilege)."""
    link = Path(link)
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True)
    if done.returncode != 0 or not link.is_dir():
        raise AssertionError("the junction %s -> %s was refused: %s"
                             % (link, target,
                                (done.stdout or done.stderr)[:300]))
    return link


class Base(gov_kit.GovCase):
    """One governor root with its real checkout, a fake host, and the file."""

    def setUp(self):
        super().setUp()
        import fake_host
        from smoke import host_server
        self.host = fake_host.FakeHost(server_id="srv-boot",
                                       host_version="2.11.0",
                                       token=host_server.TOKEN)
        self.host.start()
        self.addCleanup(self.host.stop)
        self.instances = Path(self.roots.tmp) / "instances"
        host_server.publish(self.instances, self.host)
        self.file = Path(self.roots.state) / "bootstrap.json"
        self.checkout, self.sha = self.roots.checkout()

    # -- the fixture -----------------------------------------------------
    def git(self, *args):
        tool = gov_kit.real_git()
        done = subprocess.run([tool] + list(args), cwd=self.checkout,
                              capture_output=True, text=True, timeout=300,
                              env=gov_kit._git_env(tool))
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        return done

    def worktree(self, name="very_long_lane_folder_name"):
        """A real worktree of this checkout, under the shared root."""
        path = Path(self.wt) / name
        self.git("worktree", "add", "--detach", str(path))
        return path

    def place(self, sid, title, cwd=None, archived=False, activity="idle"):
        self.host.add(sid, title, activity=activity, archived=archived)
        one = self.host.sessions[sid]
        if cwd is not None:
            one["workspace_id"] = "wd_fixture_0123456789ab"
            one["cwd"] = str(cwd)
        return sid

    def write(self, entries):
        self.file.write_text(json.dumps(entries) + "\n", encoding="utf-8")
        return entries

    def governor(self, **over):
        over.setdefault("targets", [])
        over.setdefault("fake_host", str(self.instances))
        return super().governor(**over)

    def one_tick(self, **over):
        governor = self.governor(**over)
        try:
            return governor.run_tick()
        finally:
            governor.close()

    def rows(self):
        found = self.conn.execute(
            "SELECT sid, name, lane, parent_sid, state FROM sessions "
            "ORDER BY sid").fetchall()
        return [dict(one) for one in found]

    def row(self, sid):
        for one in self.rows():
            if one["sid"] == sid:
                return one
        return None

    def cancels(self):
        return [one.get("path") or "" for one in self.host.requests
                if one.get("route") == "cancel"]


class RealPaths(Base):
    """X-1: the real folder, on both sides; only this repository's worktrees."""

    def test_links_short_names_and_the_prefix_are_this_workspace(self):
        work = self.worktree()
        sibling = Path(self.wt) / "project-b-lane"
        sibling.mkdir()
        elsewhere = Path(self.roots.tmp) / "other-project"
        elsewhere.mkdir()
        link = junction(Path(self.wt) / "junc-victim", elsewhere)
        self.addCleanup(lambda: link.exists() and link.rmdir())
        spelled = short_path(work)
        self.assertNotEqual(os.path.normcase(str(work)),
                            os.path.normcase(spelled),
                            "the fixture's volume gives the worktree a short "
                            "spelling; without one the leg proves nothing")
        self.place("sid-ours", ">> " + LANE, cwd=work)
        self.place("sid-short", ">> s7a/short", cwd=spelled)
        self.place("sid-ext", ">> s7a/ext", cwd="\\\\?\\" + str(work))
        self.place("sid-sibling", ">> other/proj-b", cwd=sibling)
        self.place("sid-junc", ">> other/via-junc", cwd=link)
        self.place("sid-rel", ">> s7a/rel", cwd=".")
        self.write([{"name": ">> " + LANE, "host_session_id": "sid-ours"},
                    {"name": ">> s7a/short", "host_session_id": "sid-short"},
                    {"name": ">> s7a/ext", "host_session_id": "sid-ext"},
                    {"name": ">> other/proj-b", "host_session_id": "sid-sibling"},
                    {"name": ">> other/via-junc", "host_session_id": "sid-junc"},
                    {"name": ">> s7a/rel", "host_session_id": "sid-rel"}])
        answer = self.one_tick().bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         ["sid-ours", "sid-short", "sid-ext"], answer)
        refused = {one["host_session_id"] for one in answer["unreadable"]}
        self.assertEqual(refused, {"sid-sibling", "sid-junc", "sid-rel"},
                         answer)


class WholeFile(Base):
    """X-2: the reconciliation is the whole file's, and ours only."""

    def test_the_whole_file_is_reconciled_and_no_foreign_session_is_a_stray(self):
        work = self.worktree("lane-a")
        other = Path(self.roots.tmp) / "other-proj-x"
        other.mkdir()
        self.place("sid-ours", ">> " + LANE, cwd=work)
        self.place("sid-other-x", ">> other/x", cwd=other)
        self.place("sid-other-unlisted", ">> other/unlisted", cwd=other)
        self.conn.execute("INSERT INTO sessions(sid, name, state) "
                          "VALUES('sid-pre-missing', '>> s7a/pre', 'imported')")
        self.conn.commit()
        self.write([{"name": ">> " + LANE, "host_session_id": "sid-ours"},
                    {"name": ">> s7a/pre",
                     "host_session_id": "sid-pre-missing"},
                    {"name": ">> other/x", "host_session_id": "sid-other-x"}])
        answer = self.one_tick().bootstrap
        self.assertEqual(answer["counts"]["file"], 3, answer["counts"])
        named = {one["session_id"]: one["where"] for one in answer["named"]}
        self.assertEqual(named.get("sid-pre-missing"),
                         "the file but not the host", answer["named"])
        self.assertNotIn("sid-other-x", named, answer["named"])
        self.assertNotIn("sid-other-unlisted", named, answer["named"])


class ParentLookup(Base):
    """X-3: the parent by id, else by a name exactly one session holds."""

    def seed(self, sid, name, parent=None):
        self.conn.execute(
            "INSERT INTO sessions(sid, name, parent_sid, state) "
            "VALUES(?, ?, ?, 'imported')", (sid, name, parent))
        self.conn.commit()

    def test_a_grandchilds_parent_may_itself_have_a_parent(self):
        self.seed("sid-p0", ">> s1/p0")
        self.seed("sid-c0", ">> >> s1/p0", "sid-p0")
        self.place("sid-gc0", ">> >> >> s1/p0", cwd=self.checkout)
        self.write([{"name": ">> >> >> s1/p0", "host_session_id": "sid-gc0"}])
        answer = self.one_tick().bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         ["sid-gc0"], answer)
        self.assertEqual(self.row("sid-gc0")["parent_sid"], "sid-c0",
                         self.rows())

    def test_a_shared_name_is_not_guessed_and_the_id_resolves_it(self):
        for sid, name in (("sid-p1", ">> s2/alpha"),
                          ("sid-ch1", ">> >> s2/alpha"),
                          ("sid-ch2", ">> >> s2/alpha"),
                          ("sid-gch1", ">> >> >> s2/alpha")):
            self.place(sid, name, cwd=self.checkout)
        entries = [{"name": ">> s2/alpha", "host_session_id": "sid-p1"},
                   {"name": ">> >> s2/alpha", "host_session_id": "sid-ch1"},
                   {"name": ">> >> s2/alpha", "host_session_id": "sid-ch2"}]
        self.write(entries + [{"name": ">> >> >> s2/alpha",
                               "host_session_id": "sid-gch1"}])
        answer = self.one_tick().bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         ["sid-p1", "sid-ch1", "sid-ch2"], answer)
        self.assertEqual([one["host_session_id"] for one in answer["rejected"]],
                         ["sid-gch1"], answer)
        self.assertIsNone(self.row("sid-gch1"), self.rows())

    def test_a_named_parent_id_resolves_the_shared_name(self):
        for sid, name in (("sid-p1", ">> s2/alpha"),
                          ("sid-ch1", ">> >> s2/alpha"),
                          ("sid-ch2", ">> >> s2/alpha"),
                          ("sid-gch1", ">> >> >> s2/alpha")):
            self.place(sid, name, cwd=self.checkout)
        entries = [{"name": ">> s2/alpha", "host_session_id": "sid-p1"},
                   {"name": ">> >> s2/alpha", "host_session_id": "sid-ch1"},
                   {"name": ">> >> s2/alpha", "host_session_id": "sid-ch2"},
                   {"name": ">> >> >> s2/alpha", "host_session_id": "sid-gch1",
                    "parent_session_id": "sid-ch1"}]
        self.write(entries)
        answer = self.one_tick().bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         ["sid-p1", "sid-ch1", "sid-ch2", "sid-gch1"], answer)
        self.assertEqual(self.row("sid-gch1")["parent_sid"], "sid-ch1",
                         self.rows())

    def test_a_parent_id_that_names_another_title_is_refused(self):
        for sid, name in (("sid-p2", ">> s3/beta"),
                          ("sid-ch3", ">> >> s3/beta"),
                          ("sid-gch2", ">> >> >> s3/beta")):
            self.place(sid, name, cwd=self.checkout)
        self.write([{"name": ">> s3/beta", "host_session_id": "sid-p2"},
                    {"name": ">> >> s3/beta", "host_session_id": "sid-ch3"},
                    {"name": ">> >> >> s3/beta", "host_session_id": "sid-gch2",
                     "parent_session_id": "sid-p2"}])
        answer = self.one_tick().bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         ["sid-p2", "sid-ch3"], answer)
        self.assertEqual([one["host_session_id"] for one in answer["rejected"]],
                         ["sid-gch2"], answer)


class LineNumbers(Base):
    """X-4: a number is checked at its entry; only that entry stops."""

    def test_an_out_of_range_line_stops_only_its_entry(self):
        self.place("sid-good", ">> s1/good", cwd=self.checkout)
        self.place("sid-huge", ">> s1/huge", cwd=self.checkout)
        self.place("sid-zero", ">> s1/zero", cwd=self.checkout)
        self.place("sid-neg", ">> s1/neg", cwd=self.checkout)
        self.place("sid-good2", ">> s1/good2", cwd=self.checkout)
        self.write([
            {"name": ">> s1/good", "host_session_id": "sid-good",
             "bootstrap_line": 1},
            {"name": ">> s1/huge", "host_session_id": "sid-huge",
             "bootstrap_line": 10 ** 25},
            {"name": ">> s1/zero", "host_session_id": "sid-zero",
             "bootstrap_line": 0},
            {"name": ">> s1/neg", "host_session_id": "sid-neg",
             "bootstrap_line": -5},
            {"name": ">> s1/good2", "host_session_id": "sid-good2",
             "bootstrap_line": 2}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer.get("state"), "imported", answer)
        self.assertEqual([one["sid"] for one in answer.get("imported") or ()],
                         ["sid-good", "sid-good2"], answer)
        refused = {one["host_session_id"] for one in answer.get("rejected") or ()}
        self.assertEqual(refused, {"sid-huge", "sid-zero", "sid-neg"}, answer)
        self.assertEqual(sorted(one["sid"] for one in self.rows()),
                         ["sid-good", "sid-good2"], self.rows())


class StopOrder(Base):
    """X-5: a stop hold sees the handover row before it runs."""

    def test_a_stop_hold_sees_the_taken_row_on_the_first_tick(self):
        self.place(OURS, ">> " + LANE, cwd=self.checkout, activity="turn")
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        governor = self.governor()
        try:
            governor.register().place_hold(
                "stop", "the owner ends every lane", "github:comment:1",
                (ifc.HoldPredicate("ticket_status",
                                   ticket_key=adapter_doubles.TICKET,
                                   ticket_state="DONE"),))
            first = governor.run_tick()
            stop = first.hold.get("stop") or {}
            self.assertIn(LANE, stop.get("lanes") or [], first.hold)
            taken_rows = [json.loads(row["payload"]) for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='stop' "
                "ORDER BY seq").fetchall()]
            self.assertTrue(any(OURS in (one.get("sessions_named") or [])
                                for one in taken_rows), taken_rows)
            time.sleep(2.2)
            governor.run_tick()
        finally:
            governor.close()
        sent = " ".join(self.cancels())
        self.assertIn(OURS, sent, self.cancels())


class GoneFile(Base):
    """X-7: the takeover's record outlives the file it took."""

    def test_a_file_removed_after_the_takeover_reads_closed(self):
        self.place(OURS, ">> " + LANE, cwd=self.checkout)
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        first = self.one_tick()
        self.assertEqual(first.bootstrap.get("state"), "imported",
                         first.bootstrap)
        self.file.unlink()
        second = self.one_tick()
        self.assertEqual(second.bootstrap.get("state"), "closed",
                         second.bootstrap)
        self.assertEqual([one["sid"] for one in second.bootstrap["skipped"]],
                         [OURS], second.bootstrap)
        self.assertEqual([one["sid"] for one in self.rows()], [OURS],
                         self.rows())


if __name__ == "__main__":
    unittest.main()
