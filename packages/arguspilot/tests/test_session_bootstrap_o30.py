#!/usr/bin/env python3
"""SES-1, the handover list taken over once (S4-O30): Part O's eight findings.

The lead's decision: the takeover is **one act**, not a stage that reads the
list again every tick. The first tick that finds `<state>/bootstrap.json` takes
it over before dispatch, records the file's digest with the result, and is then
closed; a changed file later is named and imports nothing. An entry is taken
only when the host's own title equals the name exactly (no title = not taken)
and the session is in this workspace; the row's lane is the full `sprint/lane`
the same writer stores; the row names the host instance read back now; a bad
entry is named and stops only itself; the name rule is the one titles are made
with, and a child needs its parent; the reconciliation reads archived sessions
too and its findings reach the tick's record; a BOM file reads, a directory is
named; a store whose restore is not accepted takes nothing.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_session_bootstrap_o30.py" -v
"""
import json
import sys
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
OWNER = "sid-owner-0002"
OTHER = "sid-other-0003"
ALPHA = "sid-alpha-0004"
BETA = "sid-beta-0005"
GAMMA = "sid-gamma-0006"
CHILD = "sid-child-0007"
STRAY = "sid-stray-0008"
ARCH = "sid-archived-0009"
DUP = "sid-dup-0010"
LANE = "s7a/lane-a"


class Base(gov_kit.GovCase):
    """One governor root, one fake host of its own, and the handover file."""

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

    # -- the fixture -----------------------------------------------------
    def place(self, sid, title, cwd=None, archived=False, activity="idle"):
        self.host.add(sid, title, activity=activity, archived=archived)
        one = self.host.sessions[sid]
        if cwd is not None:
            one["workspace_id"] = "wd_fixture_0123456789ab"
            one["cwd"] = str(cwd)
        return sid

    def ours(self, sid=OURS, title=">> " + LANE):
        return self.place(sid, title, cwd=self.wt)

    def write(self, entries):
        self.file.write_text(json.dumps(entries) + "\n", encoding="utf-8")
        return entries

    def governor(self, **over):
        over.setdefault("targets", [])
        over.setdefault("repo_checkout", None)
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
            "SELECT sid, name, lane, sprint, parent_sid, host_instance_id, "
            "lease_id, state FROM sessions ORDER BY sid").fetchall()
        return [dict(one) for one in found]

    def row(self, sid):
        for one in self.rows():
            if one["sid"] == sid:
                return one
        return None

    def bootstrap_events(self):
        return gov_kit.events(self.conn, entity_type="bootstrap")

    def cancels(self):
        return [one.get("path") or "" for one in self.host.requests
                if one.get("route") == "cancel"]


class Ownership(Base):
    """O-1: only a session of this workspace, titled exactly, is taken."""

    def test_an_untitled_chat_and_another_projects_session_are_not_taken(self):
        self.ours()
        self.place(OWNER, "", cwd=self.wt)          # the owner's own chat
        self.place(OTHER, ">> other/billing",
                   cwd=Path(self.roots.tmp) / "other-project")
        self.write([{"name": ">> " + LANE, "host_session_id": OURS},
                    {"name": ">> s7a/lane-b", "host_session_id": OWNER},
                    {"name": ">> other/billing", "host_session_id": OTHER}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["state"], "imported", answer)
        self.assertEqual([one["sid"] for one in answer["imported"]], [OURS],
                         answer)
        taken = {one["sid"] for one in self.rows()}
        self.assertEqual(taken, {OURS}, self.rows())
        why = {one["host_session_id"]: one["why"]
               for one in answer["unreadable"]}
        self.assertIn(OWNER, why, answer["unreadable"])
        self.assertIn("no title", why[OWNER].lower(), why)
        self.assertIn(OTHER, why, answer["unreadable"])
        self.assertIn("workspace", why[OTHER].lower(), why)

    def test_a_stop_hold_cancels_no_session_it_never_took(self):
        """GOV-4: the owner's chat and another project's lane keep running."""
        import hold_eval
        import upkeep
        self.ours()
        self.place(OWNER, "", cwd=self.wt, activity="turn")
        self.place(OTHER, ">> other/billing",
                   cwd=Path(self.roots.tmp) / "other-project",
                   activity="turn")
        self.write([{"name": ">> " + LANE, "host_session_id": OURS},
                    {"name": ">> s7a/lane-b", "host_session_id": OWNER},
                    {"name": ">> other/billing", "host_session_id": OTHER}])
        governor = self.governor()
        try:
            governor.run_tick()
            hold = governor.register().place_hold(
                "stop", "the owner ends every lane", "github:comment:1",
                (ifc.HoldPredicate("ticket_status",
                                   ticket_key=adapter_doubles.TICKET,
                                   ticket_state="DONE"),))
            active = hold_eval.active(governor.register())

            class Note:
                named, pages, conditions_seen = [], [], []

            bodies = [upkeep.stop_held(governor, Note(), active,
                                       at=stamp)
                      for stamp in ("2026-12-24T10:00:00Z",
                                    "2026-12-24T10:00:03Z")]
        finally:
            governor.close()
        self.assertEqual(bodies[-1].get("hold"), hold.hold_id, bodies)
        self.assertTrue(bodies[-1].get("stopped"), bodies)
        sent = " ".join(self.cancels())
        self.assertNotIn(OWNER, sent)
        self.assertNotIn(OTHER, sent)


class LaneRow(Base):
    """O-2: the row's lane is the full name the same writer stores."""

    def test_the_row_carries_the_full_lane_and_the_reader_finds_it(self):
        self.ours()
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        self.one_tick()
        row = self.row(OURS)
        self.assertIsNotNone(row, self.rows())
        self.assertEqual(row["lane"], LANE, row)
        self.assertIsNone(row["sprint"], row)
        self.assertEqual(row["name"], ">> " + LANE, row)
        found = session_host.lane_session(self.conn, LANE)
        self.assertIsNotNone(found, "the shipped reader finds the lane")
        self.assertEqual(found["sid"], OURS)


class BeforeDispatch(Base):
    """O-3: the file is taken over before dispatch sees the table."""

    def test_tick_one_dispatches_on_the_imported_row(self):
        self.ours(title=">> " + LANE)
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        target = dict(gov_kit.TARGET)
        report = self.one_tick(targets=[target])
        self.assertEqual(report.bootstrap["state"], "imported",
                         report.bootstrap)
        row = self.row(OURS)
        self.assertIsNotNone(row, self.rows())
        self.assertIsNotNone(row["lease_id"],
                             "the wake moved the row to its own lease")
        woken = [one for one in (report.dispatch.get("woken") or [])
                 if one.get("session_id") == OURS]
        self.assertTrue(woken, report.dispatch)


class Instance(Base):
    """O-4: the row names the host instance read back now, not a claimed one."""

    def test_the_row_names_the_published_instance_and_ignores_a_claim(self):
        self.ours()
        self.write([{"name": ">> " + LANE, "host_session_id": OURS,
                     "host_instance_id": "srv-forged"}])
        self.one_tick()
        row = self.row(OURS)
        self.assertIsNotNone(row, self.rows())
        self.assertEqual(row["host_instance_id"], "srv-boot", row)

    def test_an_unaccepted_restore_takes_nothing(self):
        import backup
        import ledger as ledger_module
        store = Path(self.roots.tmp) / "older.db"
        record = backup.take(ledger_module.Ledger(conn=self.conn), store,
                             at="2026-12-24T00:00:00")
        target = Path(self.roots.tmp) / "restored" / "control.db"
        backup.restore(Path(record.path), target, at="2026-12-24T00:10:00",
                       drill_id="drill-o30")
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.write([{"name": ">> s1/alpha", "host_session_id": ALPHA}])
        report = self.one_tick(db=str(target))
        self.assertEqual(report.bootstrap.get("state"), "named",
                         report.bootstrap)
        self.assertEqual(report.bootstrap.get("code"), ifc.CHECK_REFUSED,
                         report.bootstrap)
        self.assertIn("drill-o30", report.bootstrap.get("detail") or "")
        restored = self.roots.store(create=False)
        try:
            self.assertEqual(restored.execute(
                "SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(restored.execute(
                "SELECT COUNT(*) FROM events WHERE entity_type='bootstrap'"
            ).fetchone()[0], 0)
        finally:
            restored.close()


class TakeoverOnce(Base):
    """O-5: one act; a changed file is named; a bad entry stops only itself."""

    def test_a_second_tick_is_closed_and_imports_nothing(self):
        self.ours()
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        first = self.one_tick()
        self.assertEqual(first.bootstrap["state"], "imported", first.bootstrap)
        second = self.one_tick()
        self.assertEqual(second.bootstrap.get("state"), "closed",
                         second.bootstrap)
        self.assertEqual(second.bootstrap.get("imported"), [],
                         second.bootstrap)
        self.assertEqual([one["sid"] for one in second.bootstrap["skipped"]],
                         [OURS], second.bootstrap)
        self.assertEqual(len(self.rows()), 1, self.rows())

    def test_an_appended_file_is_named_and_imports_nothing(self):
        self.ours()
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.write([{"name": ">> " + LANE, "host_session_id": OURS}])
        self.one_tick()
        self.write([{"name": ">> " + LANE, "host_session_id": OURS},
                    {"name": ">> s1/alpha", "host_session_id": ALPHA}])
        report = self.one_tick()
        self.assertEqual(report.bootstrap.get("state"), "named",
                         report.bootstrap)
        self.assertEqual(report.bootstrap.get("code"), ifc.REQUEST_ID_REUSED,
                         report.bootstrap)
        self.assertEqual([one["sid"] for one in self.rows()], [OURS],
                         self.rows())
        named = [one for one in report.named
                 if str(one.get("call")) == "bootstrap"]
        self.assertEqual(len(named), 1, report.named)

    def test_one_bad_entry_is_named_and_the_good_ones_land(self):
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.place(BETA, ">> s1/beta", cwd=self.wt)
        self.place(GAMMA, ">> s1/gamma", cwd=self.wt)
        self.conn.execute("INSERT INTO sessions(sid, name, state) "
                          "VALUES(?, ?, 'imported')", (DUP, ">> s1/old"))
        self.conn.commit()
        self.write([{"name": ">> s1/alpha", "host_session_id": ALPHA},
                    {"name": ">> s1/beta", "host_session_id": BETA,
                     "bootstrap_line": "line-one"},
                    {"name": ">> s1/gamma", "host_session_id": GAMMA},
                    {"name": ">> s1/new", "host_session_id": DUP},
                    {"name": ">> s1/gamma", "host_session_id": GAMMA}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["state"], "imported", answer)
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         [ALPHA, GAMMA], answer)
        rejected = {one.get("host_session_id") for one in answer["rejected"]}
        self.assertEqual(rejected, {BETA, GAMMA, DUP}, answer["rejected"])
        self.assertEqual([one["sid"] for one in self.rows()],
                         [ALPHA, DUP, GAMMA], self.rows())

    def test_a_crash_between_the_rows_and_the_record_leaves_nothing_twice(self):
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.place(BETA, ">> s1/beta", cwd=self.wt)
        entries = [{"name": ">> s1/alpha", "host_session_id": ALPHA},
                   {"name": ">> s1/beta", "host_session_id": BETA}]
        self.write(entries)
        import session_bootstrap
        original = getattr(session_bootstrap, "_record", None)

        def crash(*args, **kwargs):
            raise RuntimeError("a crash between the rows and the record")

        session_bootstrap._record = crash
        try:
            first = self.one_tick()
        finally:
            if original is None:
                del session_bootstrap._record
            else:
                session_bootstrap._record = original
        self.assertEqual(first.bootstrap.get("state"), "named",
                         first.bootstrap)
        self.assertEqual([one["sid"] for one in self.rows()],
                         [ALPHA, BETA], self.rows())
        second = self.one_tick()
        self.assertEqual(second.bootstrap["state"], "imported",
                         second.bootstrap)
        self.assertEqual(second.bootstrap["imported"], [], second.bootstrap)
        self.assertEqual([one["sid"] for one in second.bootstrap["skipped"]],
                         [ALPHA, BETA], second.bootstrap)
        self.assertEqual([one["sid"] for one in self.rows()],
                         [ALPHA, BETA], self.rows())
        self.assertEqual(len(self.bootstrap_events()), 1)


class Names(Base):
    """O-6: one name rule, the one titles are made with; a child needs its
    parent."""

    def test_crafted_names_are_refused(self):
        entries, expected = [], 0
        for sid, name in (
                (ALPHA, ">>  / "),
                (BETA, ">>  /lane"),
                (GAMMA, ">> s1/ "),
                ("sid-n1", ">> s1//"),
                ("sid-n2", ">> s1/a/b/c"),
                ("sid-n3", ">> s1/alpha\nINJECTED"),
                ("sid-n4", ">> s1/a\x00b"),
                ("sid-n5", ">> ../evil"),
                ("sid-n6", ">> ./."),
                ("sid-n7", "alpha-no-prefix")):
            self.place(sid, name, cwd=self.wt)
            entries.append({"name": name, "host_session_id": sid})
            expected += 1
        self.write(entries)
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["state"], "imported", answer)
        self.assertEqual(answer["imported"], [], answer)
        self.assertEqual(len(answer["rejected"]), expected, answer["rejected"])
        self.assertEqual(self.rows(), [], self.rows())

    def test_a_child_needs_its_parent_and_carries_its_lane(self):
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.place(CHILD, ">> >> s1/alpha", cwd=self.wt)
        self.write([{"name": ">> s1/alpha", "host_session_id": ALPHA},
                    {"name": ">> >> >> s1/alpha", "host_session_id": "sid-kid"},
                    {"name": ">> >> s1/alpha", "host_session_id": CHILD}])
        self.place("sid-kid", ">> >> >> s1/alpha", cwd=self.wt)
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]],
                         [ALPHA, CHILD], answer)
        rejected = {one.get("host_session_id") for one in answer["rejected"]}
        self.assertEqual(rejected, {"sid-kid"}, answer["rejected"])
        child = self.row(CHILD)
        self.assertEqual(child["parent_sid"], ALPHA, child)
        self.assertEqual(child["lane"], "s1/alpha", child)
        found = session_host.lane_session(self.conn, "s1/alpha")
        self.assertEqual(found["sid"], ALPHA, "the child is not the lane's own")

    def test_a_child_without_its_parent_in_the_file_is_refused(self):
        self.place(CHILD, ">> >> s1/alpha", cwd=self.wt)
        self.write([{"name": ">> >> s1/alpha", "host_session_id": CHILD}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["imported"], [], answer)
        self.assertEqual([one.get("host_session_id")
                          for one in answer["rejected"]], [CHILD], answer)
        self.assertEqual(self.rows(), [], self.rows())


class Reconciliation(Base):
    """O-7: archived sessions are read; findings reach the report and record."""

    def test_an_archived_session_is_not_reported_absent(self):
        self.place(ARCH, ">> s1/arch", cwd=self.wt, archived=True)
        self.write([{"name": ">> s1/arch", "host_session_id": ARCH}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual([one["sid"] for one in answer["imported"]], [ARCH],
                         answer)
        self.assertEqual(answer["named"], [], answer["named"])
        self.assertIsNotNone(self.row(ARCH), self.rows())

    def test_findings_reach_the_report_and_the_tick_record(self):
        self.place(ALPHA, ">> s1/alpha", cwd=self.wt)
        self.place(STRAY, ">> s1/stray", cwd=self.wt)
        self.write([{"name": ">> s1/alpha", "host_session_id": ALPHA},
                    {"name": ">> s1/gone", "host_session_id": "sid-missing"}])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["state"], "imported", answer)
        named = [one for one in report.named
                 if str(one.get("call")) == "bootstrap"]
        self.assertEqual(len(named), 2, report.named)
        said = " ".join(str(one.get("detail")) for one in named)
        self.assertIn(STRAY, said)
        self.assertIn("sid-missing", said)
        record = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='tick' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        body = json.loads(record["payload"])
        self.assertEqual(body["bootstrap"]["state"], "imported", body)
        self.assertEqual([one["session_id"] for one in
                          body["bootstrap"]["named"]], [STRAY], body)


class FileShape(Base):
    """O-8: a BOM reads; a directory is named, not 'absent'."""

    def test_a_marked_file_reads(self):
        self.ours()
        body = json.dumps([{"name": ">> " + LANE,
                            "host_session_id": OURS}]) + "\n"
        self.file.write_bytes(("\ufeff" + body).encode("utf-8"))
        report = self.one_tick()
        self.assertEqual(report.bootstrap["state"], "imported",
                         report.bootstrap)
        self.assertEqual([one["sid"] for one in report.bootstrap["imported"]],
                         [OURS], report.bootstrap)

    def test_a_directory_is_named_not_absent(self):
        self.file.mkdir()
        report = self.one_tick()
        self.assertEqual(report.bootstrap.get("state"), "named",
                         report.bootstrap)
        self.assertEqual(report.bootstrap.get("code"), ifc.SCHEMA_REFUSED,
                         report.bootstrap)
        named = [one for one in report.named
                 if str(one.get("call")) == "bootstrap"]
        self.assertEqual(len(named), 1, report.named)
        self.assertIn("bootstrap.json", named[0].get("detail") or "")


if __name__ == "__main__":
    unittest.main()
