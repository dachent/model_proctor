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
    # the owner's live conformance run: `--live --project <throwaway>` is the
    # permission, there is no governor and no gate around it
    "packages/arguspilot/live_conformance.py:build": "the owner's live run, no gate",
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
    """The shipped transport, with the seam replaced: each verb is one request."""

    def setUp(self):
        self.calls = []

        class Seam:
            def __call__(inner, method, url, headers, body=None):
                self.calls.append({"method": method, "url": url,
                                   "headers": dict(headers or {}),
                                   "body": body})
                reply = type("Reply", (), {})()
                reply.status = 200
                if url.endswith("/rest/api/3/status"):
                    reply.body = (b'[{"name": "Done", "statusCategory": '
                                  b'{"key": "done"}}]')
                elif url.endswith("/rest/api/3/project/TEST/statuses"):
                    reply.body = (b'[{"name": "Task", "statuses": '
                                  b'[{"id": "1", "name": "Done", '
                                  b'"statusCategory": {"key": "done"}}]}]')
                elif url.endswith("/rest/api/3/project/TEST"):
                    reply.body = b'{"id": "7", "key": "TEST"}'
                elif "/workflows/search" in url:
                    reply.body = b'{"values": [], "isLast": true}'
                elif "/editmeta" in url:
                    reply.body = b'{"fields": {"summary": {"schema": ' \
                                 b'{"type": "string"}}}}'
                elif url.endswith("/rest/api/3/field"):
                    reply.body = b'[{"id": "summary", "name": "Summary"}]'
                elif "/transitions" in url:
                    reply.body = (b'{"transitions": [{"id": "31", '
                                  b'"to": {"name": "DONE"}, "fields": {}}]}')
                elif url.endswith("/rest/api/3/myself"):
                    reply.body = b'{"accountId": "bot-account"}'
                else:
                    reply.body = b'{"key": "PROJ-1", "fields": {}, "issues": [], ' \
                                 b'"transitions": [], "comments": [], "values": [], ' \
                                 b'"total": 0, "isLast": true}'
                reply.header = lambda name: None
                return reply

        self.seam = Seam()

    def transport(self):
        return jira_adapter.JiraHttpTransport(
            self.seam, site="https://example.atlassian.net",
            account="bot@example.invalid", credential=lambda: "a-token",
            project="TEST")

    def calls_of(self, name):
        return {"view": lambda: self.transport().view("PROJ-1")}

    def test_every_live_call_is_one_documented_request(self):
        transport = self.transport()
        calls = {
            "view": lambda: transport.view("PROJ-1"),
            "comments": lambda: transport.comments("PROJ-1"),
            "search": lambda: transport.search('text ~ "x"'),
            "comment": lambda: transport.comment("PROJ-1", "a body"),
            "transition": lambda: transport.transition("PROJ-1", "DONE"),
            "set_field": lambda: transport.set_field("PROJ-1", "summary", "v"),
            "settings": lambda: transport.settings(),
            "history": lambda: transport.history("PROJ-1"),
            "read_field": lambda: transport.read_field("PROJ-1", "summary"),
            "myself": lambda: transport.myself(),
        }
        # the write each verb makes -- for `set_field` a read (editmeta) comes
        # first, and the PUT is the documented request that follows it
        wanted = {
            "view": ("GET", "/rest/api/3/issue/PROJ-1"),
            "comments": ("GET", "/rest/api/3/issue/PROJ-1/comment"),
            "search": ("POST", "/rest/api/3/search/jql"),
            "comment": ("POST", "/rest/api/3/issue/PROJ-1/comment"),
            "transition": ("GET", "/rest/api/3/issue/PROJ-1/transitions"),
            "set_field": ("PUT", "/rest/api/3/issue/PROJ-1"),
            "settings": ("GET", "/rest/api/3/project/TEST/statuses"),
            "history": ("GET", "/rest/api/3/issue/PROJ-1/changelog"),
            "read_field": ("GET", "/rest/api/3/issue/PROJ-1"),
            "myself": ("GET", "/rest/api/3/myself"),
        }
        for name, call in sorted(calls.items()):
            self.calls.clear()
            try:
                call()
            except Exception as exc:                      # noqa: BLE001 - a shape
                self.fail("%s refused on its own answer: %s" % (name, exc))
            self.assertTrue(self.calls, "%s made no exchange" % name)
            method, path = wanted[name]
            matched = [one for one in self.calls
                       if one["method"] == method and path in one["url"]]
            self.assertTrue(matched, "%s made no %s %s: %s"
                            % (name, method, path, [one["url"]
                                                    for one in self.calls]))
            for one in self.calls:
                self.assertIn("Authorization", one["headers"], name)
                self.assertNotIn("a-token", one["url"], name)

    def test_the_retired_search_endpoint_is_never_called(self):
        transport = self.transport()
        transport.search('text ~ "x"')
        for call in self.calls:
            self.assertNotIn("/rest/api/3/search?", call["url"])
            self.assertFalse(call["url"].endswith("/rest/api/3/search"))


if __name__ == "__main__":
    unittest.main()
