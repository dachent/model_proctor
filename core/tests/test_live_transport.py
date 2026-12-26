"""The live tracker transport is gated above it, and nothing refuses a legal argv.

The lead's round-4 fault: a refusal I put in `jira_plan._acli_stdout` refused
every call the real adapter made — a read (`comment list`) as much as a write —
and no test saw it, because every test injects a transport. Two tests here:

  * the only shipped construction of `AccliTransport` is inside
    `JiraTrackerAdapter`, and every shipped construction of that adapter is
    inside `gate.gated_tracker(...)` (or a scene, whose injected transport the
    selftest token already guards);
  * the real `AccliTransport`, with `subprocess.run` replaced, runs every name in
    `LIVE_CALLS` once: the argv is the one the table names, and nothing is
    refused before the process starts.
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "packages" / "arguspilot"))
sys.path.insert(0, str(ROOT / "packages" / "arguspilot" / "gov"))
import jira_adapter  # noqa: E402
import jira_plan  # noqa: E402

TREES = ("core", "packages/arguspilot", "scripts", "harnesses")
SKIP = ("tests", "fixtures", "__pycache__")
ADAPTER = "packages/arguspilot/jira_adapter.py"

#: where the adapter is built outside its own module, and what wraps it there,
#: named by the **enclosing function** rather than a line: a line moves with
#: every edit above it and the scan would fail for a false reason, while a
#: function is as strict (the construction must be in it) and stays put. A
#: scene passes an injected transport, and the selftest token guards the
#: injection itself (C0).
BUILT = {
    "packages/arguspilot/closure_drift.py:main": "gate.gated_tracker",
    "packages/arguspilot/closure_record.py:_build": "a scene, transport "
                                                   "injected under the "
                                                   "selftest token",
    "packages/arguspilot/transition_wrapper.py:_scene_project":
        "gate.gated_tracker",
    # the family builds the raw pair at start and the governor's tick wraps it
    # once (gov/tick.py's tracker/code_host properties, the one call path)
    "packages/arguspilot/gov/adapters.py:_tracker": "gate.gated_tracker, by "
                                                    "the tick",
}


def _enclosing(lines, number):
    """The function a line stands in, or `<module>` at the top level."""
    for index in range(number - 1, -1, -1):
        match = re.match(r"^(\s*)def\s+([A-Za-z_][A-Za-z0-9_]*)", lines[index])
        if match:
            return match.group(2), index
    return "<module>", 0


def _function_body(path, name):
    """The lines of one function at the top level of a module, or None."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", line)
        if match and match.group(1) == name:
            body = []
            for rest in lines[index:]:
                if rest and not rest[0].isspace() and body:
                    break
                body.append(rest)
            return body
    return None


def shipped_files():
    for folder in TREES:
        for path in sorted((ROOT / folder).rglob("*.py")):
            parts = path.relative_to(ROOT).parts
            if any(part in SKIP for part in parts):
                continue
            yield path


def constructions():
    found = {}
    for path in shipped_files():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for number, line in enumerate(lines, 1):
            where = path.relative_to(ROOT).as_posix()
            if re.search(r"\bAccliTransport\(", line) and where != ADAPTER:
                found["%s:%d" % (where, number)] = \
                    "AccliTransport outside its own module"
            if re.search(r"(?<!class )\bJiraTrackerAdapter\(", line) \
                    and where != ADAPTER:
                name, _index = _enclosing(lines, number)
                found["%s:%s" % (where, name)] = "JiraTrackerAdapter"
    return found


class Constructions(unittest.TestCase):
    def test_the_transport_is_built_only_inside_the_adapter(self):
        for place, what in sorted(constructions().items()):
            if what == "AccliTransport outside its own module":
                self.fail("%s builds the live transport outside %s"
                          % (place, ADAPTER))

    def test_every_adapter_is_built_inside_the_gate(self):
        found = {place for place, what in constructions().items()
                 if what == "JiraTrackerAdapter"}
        self.assertEqual(sorted(found), sorted(BUILT),
                         "a new construction of the adapter: build it inside "
                         "gate.gated_tracker(...) and add it here")
        for place, wrapper in sorted(BUILT.items()):
            path_text, name = place.rsplit(":", 1)
            body = _function_body(ROOT / path_text, name)
            self.assertIsNotNone(body, "%s names no function" % place)
            if "gated_tracker" in wrapper:
                self.assertTrue(any("gated_tracker" in line for line in body),
                                "%s is not wrapped by the gate" % place)

    def test_the_scan_sees_a_bare_construction(self):
        sample = "adapter = jira_adapter.JiraTrackerAdapter()"
        self.assertTrue(re.search(r"(?<!class )\bJiraTrackerAdapter\(", sample))
        self.assertFalse(re.search(r"\bAccliTransport\(",
                                   "class AccliTransport:"))


class RealTransport(unittest.TestCase):
    """The real transport with the process replaced: no argv may refuse."""

    def setUp(self):
        self.ran = []
        self.saved = jira_plan.subprocess.run

        def fake_run(argv, *args, **kwargs):
            self.ran.append(list(argv))

            class Done:
                returncode = 0
                stdout = '{"key": "PROJ-1", "fields": {}}'
                stderr = ""
            return Done()

        jira_plan.subprocess.run = fake_run
        self.addCleanup(setattr, jira_plan.subprocess, "run", self.saved)

    def test_every_live_call_runs_and_its_argv_is_the_table(self):
        transport = jira_adapter.AccliTransport()
        calls = {
            "view": lambda: transport.view("PROJ-1"),
            "comments": lambda: transport.comments("PROJ-1"),
            "search": lambda: transport.search("project = PROJ"),
            "comment": lambda: transport.comment("PROJ-1", "a body"),
            "transition": lambda: transport.transition("PROJ-1", "DONE"),
            "set_field": lambda: transport.set_field("PROJ-1", "f", "v"),
            "settings": lambda: transport.settings(),
            "history": lambda: transport.history("PROJ-1"),
            "read_field": lambda: transport.read_field("PROJ-1", "f"),
            # AUT-2/OPS-B: the account the credential writes as, through the
            # transport's own call (the adapter's `_myself` uses this one)
            "myself": lambda: transport._call("myself"),
        }
        self.assertEqual(sorted(calls), sorted(jira_adapter.LIVE_CALLS),
                         "a live call has no case here, so nothing would see it")
        for name in sorted(jira_adapter.LIVE_CALLS):
            self.ran.clear()
            try:
                calls[name]()
            except ValueError as exc:
                self.fail("%s refused before the process started: %s"
                          % (name, exc))
            except Exception:                          # noqa: BLE001 - the argv is the point
                pass
            self.assertTrue(self.ran, "%s started no process" % name)
            argv = self.ran[0]
            self.assertEqual(argv[:3], ["acli", "jira", "workitem"], name)
            wanted = jira_adapter.LIVE_CALLS[name]
            self.assertEqual(len(argv) - 3, len(wanted), (name, argv))
            for index, part in enumerate(wanted):
                if "{" not in part:
                    self.assertEqual(argv[3 + index], part, name)

    def test_a_read_verb_is_never_refused_by_the_transport(self):
        jira_plan._acli_stdout(["comment", "list", "--key", "PROJ-1", "--json"])
        self.assertEqual(self.ran[0][-1], "--json")


if __name__ == "__main__":
    unittest.main()
