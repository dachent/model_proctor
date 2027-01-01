#!/usr/bin/env python3
"""The doctor's rows are written by the modules it names, and a healthy store is clean.

Two faults this file exists to keep closed (the lead's OPS-B, 2026-12-26):

  * a row whose module does not exist, which no reading can ever fill: it read
    `NOT_RECORDED` for ever and held the doctor at 1;
  * a count row that reads `NOT_RECORDED` when the count is zero, so a healthy
    install that never restarted and never met a 429 could not be clean.

The store the last test reads is not hand-made: one real `GovCase` root, two
ticks of the shipped governor on the fake family, one turn the fake host
answered, and `ops probes` over the same roots. The doctor then answers 0.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_ops_b_doctor.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE,):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import ops  # noqa: E402
import views  # noqa: E402

PKG = Path(__file__).resolve().parents[1]
REPO = PKG.parents[1]
GOV = PKG / "gov"
TICKET = gov_kit.adapter_doubles.TICKET

#: The module that writes each row, and a token that proves it does. The module
#: is the second-to-last field of `views.SOURCES`; this table is the claim the
#: source list makes, row by row.
WRITERS = {
    "last_tick": "entity_type=\"tick\"",
    "tickets": "def create_ticket",
    "open_holds": "owner_holds",
    "open_incidents": "def open_incident",
    "outcome_unknown": "OUTCOME_UNKNOWN",
    "leases_held": "leases",
    "backup": "INSERT INTO backups",
    "spool_oldest": "def write_request",
    "wal_bytes": "-wal",
    "usage": "INSERT INTO usage",
    "tracker_read": "\"tracker_read\"",
    "restriction_read": "\"restriction_read\"",
    "governor_restarts": "\"governor_restart\"",
    "code_host_requests": "remote_write_intents",
    "code_host_429": "\"code_host_429\"",
    "anchor": "\"anchor_state\"",
    "owner_account": "\"owner_account\"",
}


def module_path(relative):
    """A SOURCES module name as a file of this tree."""
    if relative.startswith("gov/"):
        return GOV / relative.split("/", 1)[1]
    return REPO / relative


class Sources(unittest.TestCase):
    """Every module the doctor names is in the tree and writes its own row."""

    def test_every_named_module_exists(self):
        missing = [relative for _n, _l, _b, _s, relative in views.SOURCES
                   if not module_path(relative).is_file()]
        self.assertEqual(missing, [])

    def test_every_named_module_writes_the_row_it_owns(self):
        problems = []
        for name, _label, _bound, _step, relative in views.SOURCES:
            token = WRITERS.get(name)
            if token is None:
                problems.append("%s has no claim in this test" % name)
                continue
            source = module_path(relative).read_text(encoding="utf-8")
            if token not in source:
                problems.append("%s: %s does not write it (%r is absent)"
                                % (name, relative, token))
        self.assertEqual(problems, [])

    def test_the_two_count_rows_are_built_from_a_recorded_reading(self):
        """A count of 0 is a reading only when the store says it was read.

        OPS-B's promise is kept by the writers, not by an unconditional OK: the
        governor records its own process row (`governor_start` /
        `governor_restart`) and one rate-limit read per tick
        (`code_host_429_read`, zero included), so a healthy store reads 0 with a
        time; a store where nothing wrote either reads NOT_RECORDED (test_doctor).
        """
        source = (PKG / "views.py").read_text(encoding="utf-8")
        for token in ("'governor_start'", "'code_host_429_read'"):
            self.assertIn(token, source)
        upkeep = (GOV / "upkeep.py").read_text(encoding="utf-8")
        for token in ('"governor_start"', '"governor_restart"',
                      '"code_host_429_read"'):
            self.assertIn(token, upkeep)
        # the rows are built from that reading: each count has its NOT_RECORDED
        # branch, taken when nothing wrote the reading
        for token in ('if not process["n"]:', 'if not read["n"]:'):
            self.assertIn(token, source)


class CleanStore(GovCase):
    """A real governor, two ticks and one turn: the doctor answers 0."""

    LANE = "s7a/lane-a"

    def _governor(self):
        """A project that names both owners: the doctor reads the accounts."""
        project = dict(gov_kit.PROJECT)
        project["code"] = dict(project["code"], owner="acct-code-owner")
        project["tracker"] = dict(project["tracker"], owner="acct-owner")
        governor = self.governor(anchor_issue=TICKET,
                                 anchor_author="acct-owner",
                                 backup_interval_seconds=1, project=project)
        # the platform double states the account the governor writes as
        # the platform states the author of what the governor writes
        governor._raw_tracker.author = "svc-agent"
        return governor

    def _started(self, report):
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == self.LANE:
                return one["session_id"]
        return None

    def _one_turn(self, governor, sid):
        """One finished turn, and a host that reports what it spent on it.

        The fake host's own turn record carries no numbers (its API description
        states none), so this stand-in adds them to the turn it answers with:
        GOV-5 records what the host reports, and a host that reports nothing
        writes UNKNOWN by design. The store is still the tick's own.
        """
        fake = governor.host.fake
        session = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(session, "p-1",
                     {"content": [{"type": "text", "text": "an answer"}]})
        fake.finish(sid, "completed")
        real = governor.host.turns

        def turns_with_usage(session_id, **kwargs):
            out = []
            for one in real(session_id, **kwargs) or ():
                body = dict(one) if isinstance(one, dict) else dict(vars(one))
                body["usage"] = {"input_tokens": 5, "output_tokens": 7}
                out.append(body)
            return out

        governor.host.turns = turns_with_usage

    def _doctor(self):
        return ops.doctor(str(self.roots.state), now=None,
                          db_path=str(self.roots.db),
                          spool_root=str(self.roots.spool))

    def test_a_healthy_store_reads_clean(self):
        governor = self._governor()
        first = self.tick(governor)
        sid = self._started(first)
        self.assertIsNotNone(sid, first.dispatch)
        self._one_turn(governor, sid)
        self.tick(governor)
        # one hold the governor pages: its own comment states its account, so
        # the doctor's `owner_account` row is a reading and not `unknown`
        import grant_register
        import ledger as ledger_module
        import interfaces as ifc
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))
        register.place_hold("ticket:" + TICKET, "waits on a test that is not green",
                            "jira:comment:900",
                            [ifc.HoldPredicate("at_green", at_id="AT-999")])
        self.tick(governor)
        scratch = self.roots.tmp / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        # the two host homes this case's probes may try, in the case's own
        # folder: the product takes them as roots, and a folder that is not
        # there is UNKNOWN rather than a clean row
        home = self.roots.tmp / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        (home / ".kimi-code").mkdir(parents=True, exist_ok=True)
        ops.probes(str(self.roots.state), roots={
            "state": str(self.roots.state), "custody": str(self.roots.custody),
            "gov": str(self.roots.gov), "scratch": str(scratch),
            "claude_home": str(home / ".claude"),
            "kimi_home": str(home / ".kimi-code")},
            out=str(self.roots.state / "probes.json"),
            stop="auto")
        body = self._doctor()
        # the doctor's own rule names what it owes (S4-O27 L-4: a place the
        # harness never writes answers `not measured`, exempt by name and by
        # that answer); a copy of the rule here counts it as a hole
        owed = [one["name"] for one in body["not_clean"]]
        self.assertEqual(owed, [], body["not_clean"])
        self.assertTrue(body["clean"], body["not_clean"])
        # the two count rows a healthy install reads: 0, recorded with its time
        rows = {one["name"]: one for one in body["rows"]}
        for name in ("governor_restarts", "code_host_429"):
            self.assertEqual(rows[name]["state"], views.OK, rows[name])
            self.assertEqual(rows[name]["value"], 0, rows[name])
            self.assertTrue(rows[name]["at"], rows[name])
        # 4.10's per-lane line, from the ledger: the lane, the session, the age
        # of the last turn the governor checked
        lanes = [one for one in body["status"]["lanes"]
                 if one["lane"] == self.LANE]
        self.assertEqual(len(lanes), 1, body["status"].get("lanes"))
        self.assertEqual(lanes[0]["sid"], sid)
        self.assertIsNotNone(lanes[0]["last_turn_at"], lanes[0])
        self.assertIsNotNone(lanes[0]["age"], lanes[0])


if __name__ == "__main__":
    unittest.main()
