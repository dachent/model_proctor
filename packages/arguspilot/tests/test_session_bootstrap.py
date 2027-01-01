#!/usr/bin/env python3
"""SES-1: the handover list (`<state>/bootstrap.json`) and the governor's tick.

The lead's decision: the source is one file in the governor's state folder, a
list of `{name, host_session_id}`, and the caller is the governor's own tick —
where the store and the host are live — **before** the sessions stage.

What the node holds, through the real `Governor.tick()` and the fake host in
another process's shape (an instance record the `fake` family reads):

* every entry is read back from the host **first**; an entry whose session the
  host does not know, or whose name breaks the naming rule, is named and not
  imported; the others are;
* a second tick, and a restart (a new governor on the same store), import
  nothing twice;
* an unreadable file is named and holds no other work: the import is the only
  thing it stops;
* the file is never written to — the digest before and after is the same.
"""
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gov_kit  # noqa: E402
import tick  # noqa: E402

ALPHA = "sid-alpha-0001"
BETA = "sid-beta-0002"
UNKNOWN = "sid-absent-0003"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class BootstrapList(gov_kit.GovCase):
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
        self.host.add(ALPHA, ">> s1/alpha")
        self.host.add(BETA, ">> s1/beta")
        # SES-1 (O-1): a session is taken only when the host shows it in this
        # workspace; the fixture's host answers the folder the governor knows
        for sid in (ALPHA, BETA):
            self.host.sessions[sid]["workspace_id"] = "wd_fixture_0123456789ab"
            self.host.sessions[sid]["cwd"] = str(self.wt)
        self.file = Path(self.roots.state) / "bootstrap.json"

    # -- the fixture -----------------------------------------------------
    def write_list(self, entries):
        self.file.write_text(json.dumps(entries) + "\n", encoding="utf-8")
        return digest(self.file)

    def an_old_file(self):
        self.file.write_bytes(b"{not json at all\n")
        return digest(self.file)

    def governor(self, **over):
        over.setdefault("targets", [])
        over.setdefault("repo_checkout", None)
        over.setdefault("fake_host", str(self.instances))
        return super().governor(**over)

    def one_tick(self):
        governor = self.governor()
        try:
            return governor.run_tick()
        finally:
            governor.close()

    def rows(self):
        found = self.conn.execute(
            "SELECT sid, name, read_back, state FROM sessions ORDER BY sid"
        ).fetchall()
        return [dict(one) for one in found]


class ImportedOnce(BootstrapList):

    def test_each_entry_is_read_back_and_the_bad_ones_are_named(self):
        before = self.write_list([
            {"name": ">> s1/alpha", "host_session_id": ALPHA},
            {"name": "alpha", "host_session_id": BETA},
            {"name": ">> s1/gamma", "host_session_id": UNKNOWN},
        ])
        report = self.one_tick()
        answer = report.bootstrap
        self.assertEqual(answer["state"], "imported", answer)
        self.assertEqual([one["sid"] for one in answer["imported"]], [ALPHA])
        self.assertEqual([one["name"] for one in answer["rejected"]],
                         ["alpha"], answer["rejected"])
        self.assertEqual([one["host_session_id"] for one in answer["unreadable"]],
                         [UNKNOWN], answer["unreadable"])
        rows = self.rows()
        self.assertEqual([one["sid"] for one in rows], [ALPHA])
        self.assertEqual(rows[0]["name"], ">> s1/alpha")
        self.assertEqual(rows[0]["read_back"], ">> s1/alpha")
        self.assertEqual(rows[0]["state"], "imported")
        self.assertEqual(digest(self.file), before, "the file is never written")

    def test_a_second_tick_and_a_restart_import_nothing_twice(self):
        self.write_list([{"name": ">> s1/alpha", "host_session_id": ALPHA}])
        first = self.one_tick()
        self.assertEqual(len(first.bootstrap["imported"]), 1, first.bootstrap)
        second = self.one_tick()
        self.assertEqual(second.bootstrap["imported"], [], second.bootstrap)
        self.assertEqual([one["sid"] for one in second.bootstrap["skipped"]],
                         [ALPHA])
        restarted = self.one_tick()               # a new governor, same store
        self.assertEqual(restarted.bootstrap["imported"], [], restarted.bootstrap)
        self.assertEqual([one["sid"] for one in restarted.bootstrap["skipped"]],
                         [ALPHA])
        self.assertEqual(len(self.rows()), 1, self.rows())

    def test_an_unreadable_file_is_named_and_holds_no_other_work(self):
        before = self.an_old_file()
        report = self.one_tick()
        self.assertEqual(report.bootstrap.get("state"), "named", report.bootstrap)
        self.assertEqual(report.bootstrap.get("code"), "schema_refused",
                         report.bootstrap)
        named = [one for one in report.named
                 if str(one.get("call")) == "bootstrap"]
        self.assertEqual(len(named), 1, report.named)
        self.assertIn("bootstrap.json", named[0].get("detail") or "")
        # the import is the only thing the file stops: the tick completes and the
        # stages after it ran
        self.assertGreater(report.tick, 0, report.tick)
        self.assertFalse(report.refused, report.refused)
        self.assertIn("sessions", report.as_dict())
        self.assertEqual(self.rows(), [])
        self.assertEqual(digest(self.file), before)

    def test_an_absent_file_is_no_work_at_all(self):
        self.assertFalse(self.file.exists())
        report = self.one_tick()
        self.assertEqual(report.bootstrap.get("state"), "absent",
                         report.bootstrap)
        self.assertEqual([one for one in report.named
                          if str(one.get("call")) == "bootstrap"], [])


if __name__ == "__main__":
    unittest.main()
