#!/usr/bin/env python3
"""LED-4#9, r17 (5): the ledger's own rows after a kill, on a file-backed host.

The plan's sentence: "the governor is killed after each kind of remote write and
before its result row: after the restart one remote object and one completed row
exist." `test_e2eb_writer_kills` shows it for the **approval**; these are the two
the second reading found missing, each with a real process and the platform in a
file (the object is saved before its answer is held, so the kill lands between):

* the **withdrawal**: killed after its check landed, the restart's read completes
  the row -- `CONFIRMED`, with the content hash compared (so the row rests on a
  hash read, not on the attempt mark: a host that answered no hash leaves the
  read-back `content not compared` and this case goes red), and one object only.
  On Bitbucket the withdrawal is the *absence* of our approval, so the row says
  what it read in words and claims no object (r17 (1)).
* the **findings list**: a `status_write` whose object stands on the **code
  host**. The restart asks it there (`remote_writes.adapter_of`), and the look-up
  reads the check `post_findings` wrote -- settled at the tracker, or read as a
  comment, the row stays open for ever (the routing is mutation 6 of the reading).

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_s3f_ledger_kills.py" -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))
sys.path.insert(0, str(PKG / "gov"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402
import approval  # noqa: E402
import hosts  # noqa: E402
import platform_double as double  # noqa: E402
import wiring  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s3f-kill"
HEAD = double.HEAD_SHA
CHILD = Path(__file__).resolve().parent / "ledger_child.py"


def _template():
    if not getattr(_template, "root", None):
        root = Path(tempfile.mkdtemp(prefix="bvh-s3f-store-"))
        (root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        conn = schema.open_control(root / "control.db", create=True)
        import incidents_migrate
        incidents_migrate.import_json(conn)
        conn.close()
        _template.root = root
    return _template.root


class Bed:
    """One store, one platform in a file, and a child process to kill."""

    def __init__(self, test, dialect="github"):
        self.dialect = dialect
        self.root = Path(tempfile.mkdtemp(prefix="bvh-s3f-"))
        test.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        origin = _template()
        for name in ("control.db", "control.db-wal", "control.db-shm",
                     "incidents.json"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.root / name))
        self.db = self.root / "control.db"
        self.code = self.root / "code-host.json"
        self.state = double.platform()
        self.state.branches["topic"] = HEAD
        self.number = self.state.add_pr("topic", double.BASE_BRANCH,
                                        "a change", "")
        double.save(self.state, self.code)
        self.conn = schema.open_control(self.db, create=False)
        test.addCleanup(self.conn.close)
        self.processes = []
        test.addCleanup(self.close)

    def close(self):
        for proc in self.processes:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=30)
            except Exception:                      # noqa: BLE001 - cleanup
                pass
        self.disarm()

    # -- the delay and the child -------------------------------------------
    def arm(self, seconds=3.0):
        Path(double.delay_path(str(self.code))).write_text(
            json.dumps({"seconds": float(seconds)}), encoding="utf-8")

    def disarm(self):
        path = Path(double.delay_path(str(self.code)))
        if path.exists():
            path.unlink()

    def spawn(self, mode):
        proc = subprocess.Popen(
            [sys.executable, str(CHILD), mode, str(self.db), str(self.code),
             str(self.number), HEAD, self.dialect],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(REPO_ROOT))
        self.processes.append(proc)
        return proc

    def objects(self, name):
        """What the platform holds under this name, in this dialect's shape."""
        state = double.load(str(self.code))
        if self.dialect == "bitbucket":
            return [one for one in state.statuses.get(HEAD, ())
                    if str(one.get("key") or one.get("name") or "") == name]
        out = []
        for one in state.checks.get(HEAD, ()):
            if one.get("name") == name:
                out.append(one)
        return out

    def kill_when_landed(self, mode, name):
        """Kill the child once its object is on the platform, before its answer."""
        self.arm()
        proc = self.spawn(mode)
        deadline = time.time() + 120
        landed = False
        try:
            while time.time() < deadline:
                if self.objects(name):
                    landed = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=60)
        finally:
            self.disarm()
        return {"landed": landed, "rc": proc.returncode,
                "err": (proc.stderr.read() if proc.stderr else "")}

    # -- the restart --------------------------------------------------------
    def restart(self):
        """The next run's writer and the tick's own settle stage over the store."""
        self.conn.commit()
        conn = schema.open_control(self.db, create=False)
        gate = outbound_gate.OutboundGate(conn=conn, lane=LANE, policy=POLICY)
        leases = leases_module.LeaseStore(self.db)
        writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo=double.REPO, gate=gate,
            settle_seconds=30, clock=time.time, sleep=lambda seconds: None,
            lease_store=leases)
        raw = (hosts.GitHubHost(double.github_in_file(self.code), double.REPO,
                                principal=double.APP)
               if self.dialect == "github"
               else hosts.BitbucketHost(
                   double.bitbucket_in_file(self.code), double.REPO))
        gated = gate.gated_code_host(raw)
        self._restart = (conn, writer, leases, gate)
        governor = SimpleNamespace(
            writer=lambda: writer,
            code_host=gated,
            tracker=gate.gated_tracker(_NullTracker()))
        return wiring.settle_writes(governor)

    def rows(self, kind):
        self.conn.commit()
        return [dict(one) for one in self.conn.execute(
            "SELECT i.intent_id, i.key, i.kind, i.state, i.body_hash, r.outcome, "
            "r.remote_id, r.read_back FROM remote_write_intents i LEFT JOIN "
            "remote_write_results r ON r.intent_id = i.intent_id "
            "WHERE i.kind=?", (kind,))]


class _NullTracker:
    """A tracker with nothing to answer: this store holds no tracker intent."""

    def lookup_by_key(self, intent_key):
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, intent_key)


class TheWithdrawalKill(unittest.TestCase):
    """The withdrawal killed after its write, before its result row."""

    def test_github_completes_the_withdrawal_s_own_row(self):
        bed = Bed(self, "github")
        killed = bed.kill_when_landed("withdraw", double.GOVERNOR_CHECK)
        self.assertTrue(killed["landed"], killed)
        self.assertNotEqual(killed["rc"], 0, killed)
        self.assertEqual(len(bed.objects(double.GOVERNOR_CHECK)), 1, killed)
        rows = bed.rows("approval")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["state"], "WRITTEN", rows)
        self.assertEqual(rows[0]["outcome"], "OUTCOME_UNKNOWN", rows)
        self.assertEqual(approval.parse_key(rows[0]["key"]).state,
                         approval.WITHDRAWN, rows)

        body = bed.restart()
        rows = bed.rows("approval")
        self.assertEqual(rows[0]["state"], "CONFIRMED",
                         "the withdrawal's row was left open: %s" % (body,))
        self.assertEqual(rows[0]["outcome"], "LANDED", rows)
        self.assertEqual(str(rows[0]["read_back"]), str(rows[0]["body_hash"]),
                         "the row rests on the attempt mark, not on a hash "
                         "read: %s" % (rows[0],))
        self.assertTrue(rows[0]["remote_id"], rows[0])
        self.assertEqual(len(bed.objects(double.GOVERNOR_CHECK)), 1,
                         "the settle wrote the withdrawal a second time")

    def test_bitbucket_never_confirms_a_withdrawal_it_did_not_hear_back_from(self):
        """r22: an absence is not an answer. The killed DELETE left no answer in
        the row, so the sweep does not confirm it; past the window it is written
        again, and the repeated DELETE's own answer confirms it."""
        bed = Bed(self, "bitbucket")
        killed = bed.kill_when_landed("withdraw", double.GOVERNOR_CHECK)
        self.assertTrue(killed["landed"], killed)
        self.assertEqual(len(bed.objects(double.GOVERNOR_CHECK)), 1, killed)
        body = bed.restart()
        rows = bed.rows("approval")
        self.assertNotEqual(rows[0]["state"], "CONFIRMED",
                            "a withdrawal with no answer confirmed: %s (%s)"
                            % (rows[0], body))
        self.assertIn("answer", str(body["settled"][0]["reason"]).lower(), body)
        self.assertFalse(rows[0]["read_back"],
                         "the row claims an answer nobody read: %s" % (rows[0],))
        # the window passes with the answer still missing: written again
        bed.conn.execute("UPDATE remote_write_results SET written_at=? WHERE "
                         "intent_id=?",
                         ("2000-01-01T00:00:00Z", rows[0]["intent_id"]))
        bed.conn.commit()
        bed.restart()
        rows = bed.rows("approval")
        self.assertEqual(rows[0]["outcome"], "NOT_FOUND",
                         "the unanswered withdrawal was not marked for a resend: "
                         "%s" % (rows,))


class TheFindingsKill(unittest.TestCase):
    """The findings list killed after its write, before its result row."""

    def test_the_findings_row_is_completed_at_the_code_host(self):
        bed = Bed(self, "github")
        killed = bed.kill_when_landed("findings", approval.FINDINGS_CHECK)
        self.assertTrue(killed["landed"], killed)
        self.assertNotEqual(killed["rc"], 0, killed)
        self.assertEqual(len(bed.objects(approval.FINDINGS_CHECK)), 1, killed)
        rows = bed.rows("status_write")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["state"], "WRITTEN", rows)
        self.assertEqual(rows[0]["outcome"], "OUTCOME_UNKNOWN", rows)

        body = bed.restart()
        rows = bed.rows("status_write")
        self.assertEqual(rows[0]["state"], "CONFIRMED",
                         "a findings row can never settle: %s (%s)"
                         % (rows[0], body))
        self.assertEqual(rows[0]["outcome"], "LANDED", rows)
        self.assertEqual(str(rows[0]["read_back"]), str(rows[0]["body_hash"]),
                         "the row rests on the attempt mark, not on a hash "
                         "read: %s" % (rows[0],))
        self.assertEqual(len(bed.objects(approval.FINDINGS_CHECK)), 1,
                         "the settle wrote the list a second time")
        if isinstance(body, dict) and body.get("settled"):
            self.assertTrue(all(one["state"] == "CONFIRMED"
                                for one in body["settled"]), body)


if __name__ == "__main__":
    unittest.main()
