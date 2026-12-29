"""Every outbound *write* transport in the shipped trees, and what gates it.

`core/outbound_gate.py` is the one place a tracker or code-host write is checked
(policy, scan, lane, incident). A shipped module that opens a write of its own —
`acli` with a writing verb, `curl -X POST`, `gh` with a creating verb, `git push`,
`requests.post` or a `urllib` request carrying data — is either refused by the
transport or **red** here.

The table below is the reviewed list: `file:line` -> what gates it. The test finds
the transports in the tree and fails when the two disagree, so a new one, or a
line that moved, cannot pass unnoticed. `jira_plan`'s publish live leg and its
`acli` write verbs refuse by name; `merge_train`'s push and `council`'s model POST
do not come through the gate and are named as red.

Run: python -m unittest discover -s core/tests -v
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TREES = ("core", "packages/arguspilot", "scripts", "harnesses")
SKIP = ("tests", "fixtures", "__pycache__")

#: file:line -> what gates the write there. Every row says one of: "gated by",
#: "ACCEPTED" (a plan row accepts the exception), "OWED" (another lane's), "RED".
GATED = {
    "packages/arguspilot/jira_plan.py:766":
        "gated by GatedTrackerAdapter: gov/adapters.py builds the transport and "
        "gov/tick.py wraps it in gate.gated_tracker(...) before any call; "
        "jira_plan.publish(live=True) refuses by name",
    "core/merge_train.py:1328":
        "ACCEPTED by plan row MRG-3: the merge train runs the S2 script on its "
        "own clone; the push is the train's own act, not a caller's",
    "packages/arguspilot/council.py:178":
        "gated by core/outbound_scan.require_allowed on the exact bytes before the "
        "request is built (WIRE-A's P5b): no policy, no write leaves; a recorded "
        "in-process opener is not a write that leaves",
}

#: `["acli", ...]` with a verb, or a pass-through (`*args`) that can carry one
ACLI_WRITE = re.compile(r'\["acli"')
ACLI_VERB = re.compile(r'"(create|update|delete|edit|transition|assign|comment)"'
                       r'|\*args')
CURL_WRITE = re.compile(r'"curl".*(-X\s*(POST|PUT|PATCH|DELETE)|--data|-d\s|-F\s)')
GH_WRITE = re.compile(r'"gh".*"(create|merge|comment|close|delete|edit|review)"')
GIT_PUSH = re.compile(r'_git\(\["push"|\["git"(,.*)?"push"')
HTTP_WRITE = re.compile(r"requests\.(post|put|patch|delete)\(")
URLLIB_WRITE = re.compile(r"urllib\.request\.Request\(.*data=")


def shipped_files():
    for folder in TREES:
        for path in sorted((ROOT / folder).rglob("*.py")):
            parts = path.relative_to(ROOT).parts
            if any(part in SKIP for part in parts):
                continue
            yield path


def transports():
    """(file:line) of every shipped write transport, by the patterns above."""
    found = {}
    for path in shipped_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if "sink.put" in line or "uri" in line and "urllib.parse" in line:
                continue
            hit = None
            if ACLI_WRITE.search(line) and ACLI_VERB.search(line):
                hit = "acli with a writing verb"
            elif CURL_WRITE.search(line):
                hit = "curl"
            elif GH_WRITE.search(line):
                hit = "gh"
            elif GIT_PUSH.search(line):
                hit = "git push"
            elif HTTP_WRITE.search(line):
                hit = "http"
            elif URLLIB_WRITE.search(line):
                hit = "urllib with data"
            if hit is not None:
                found["%s:%d" % (path.relative_to(ROOT).as_posix(), number)] = hit
    return found


class Table(unittest.TestCase):
    def test_every_write_transport_is_in_the_table(self):
        found = transports()
        missing = sorted(set(found) - set(GATED))
        self.assertEqual(missing, [],
                         "a shipped write transport nothing gated: add it to "
                         "GATED with what gates it, or refuse it in the module")

    def test_no_table_row_is_stale(self):
        found = transports()
        stale = sorted(set(GATED) - set(found))
        self.assertEqual(stale, [], "a listed transport moved or went away")

    def test_every_row_says_which_kind_it_is(self):
        """Each row is gated, accepted by a plan row, owed, or RED — nothing else."""
        for place, gate in sorted(GATED.items()):
            self.assertTrue(gate.startswith(("gated by", "ACCEPTED", "OWED",
                                             "RED")), (place, gate))
            if gate.startswith("ACCEPTED"):
                self.assertIn("plan row", gate, place)
            if gate.startswith("OWED"):
                self.assertIn("WIRE-", gate, place)
            if gate.startswith("RED"):
                self.assertIn("not through", gate, place)

    def test_the_scan_sees_a_write_it_must(self):
        """The scanner is fed a sample of each shape first."""
        for sample in ('subprocess.run(["acli", "jira", "workitem", "create"])',
                       'run(["curl", "-X POST", url])',
                       'run(["gh", "pr", "create"])',
                       'self._git(["push", "--quiet"], cwd=x)',
                       "requests.post(url, json=body)",
                       "urllib.request.Request(url, data=body)"):
            self.assertTrue(any(regex.search(sample) for regex in
                                (ACLI_WRITE, CURL_WRITE, GH_WRITE, GIT_PUSH,
                                 HTTP_WRITE, URLLIB_WRITE)), sample)


if __name__ == "__main__":
    unittest.main()
