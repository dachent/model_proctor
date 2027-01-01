#!/usr/bin/env python3
"""The governed project's register, read at the target's base (GOV-5, CTL-7).

The register is the project's own: `read_blob` at the target's `base_ref`
through the code host, never the repository this module ships in and never a
checkout a lane could have edited. Each base is read once per tick and judged
on its own — a conflicting register refuses that project's starts and pages
once; a project with no register is `none`, English, and starts; an unreadable
base is `unknown` and refuses by name.

Every test is the shipped tick; the register path is the real `bar.hosts`
GitHub adapter over the recorded platform (`platform_double`), so the 404, the
blob and the branch are the service's own shapes. The kit's fake answers the
other code-host reads.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_standing.py" -v
"""
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote, urlparse

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
from bar import hosts as bar_hosts  # noqa: E402

TICKET = adapter_doubles.TICKET
BASE_OK = "integration/s1"
BASE_CONFLICT = "release/two"
BASE_BAD = "release/bad"
BASE_NONE = "release/none"
BASE_DOWN = "release/down"
BASE_ABSENT = "release/absent"
GERMAN = ("Der Ablauf ist abgeschlossen und die Pruefung ist fertig und der "
          "Bericht ist geschrieben worden und die Ablage ist geordnet und die "
          "Sitzung ist beendet worden.")


def _real_register():
    path = gov_kit.REPO / "docs" / "controls" / "rule-register.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _target(key, lane, base):
    body = dict(gov_kit.TARGET)
    body.update(key=key, lane=lane, tracker_ticket=TICKET, base_ref=base,
                repo=platform_double.REPO)
    return body


class _Host:
    """The platform answers every path at these bases; the kit the rest."""

    def __init__(self, state, fake, bases, down=()):
        transport = platform_double.github(state)
        if down:
            answered = transport

            def transport(method, url, headers, payload):
                path = unquote(urlparse(url).path)
                query = unquote(urlparse(url).query)
                if "/contents/" in path and any(one in query for one in down):
                    return platform_double.Answer(500, {"message": "boom"})
                return answered(method, url, headers, payload)
        self._platform = bar_hosts.GitHubHost(transport, platform_double.REPO)
        self._fake = fake
        self._bases = set(bases)

    def read_head(self, ref):
        if ref in self._bases:
            return self._platform.read_head(ref)
        return self._fake.read_head(ref)

    def read_blob(self, rev, path):
        """Every path at these bases is the platform's own answer.

        The platform states the base's tree; a path its tree does not hold is
        the platform's 404 (the G0 gate's manifest read, AUT-2 R24, included).
        """
        if rev in self._bases:
            return self._platform.read_blob(rev, path)
        return self._fake.read_blob(rev, path)

    def __getattr__(self, name):
        return getattr(self._fake, name)


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.state = platform_double.platform()
        register = _real_register()
        # the base's own text: not the repository's (which the test names below)
        register["rules"][0]["text"] = "The governed project's own rule at its base."
        register["policy"] = {"languages": ["en", "de"], "source": "project A"}
        self.state.trees["tree-base"]["docs/controls/rule-register.json"] = \
            "blob-reg-a"
        self.state.blobs["blob-reg-a"] = json.dumps(register).encode("utf-8")
        conflict = _real_register()
        conflict["rules"][1]["config_key"] = "ci.python_version"
        conflict["rules"][1]["required_value"] = "3.11"
        self.state.branches[BASE_CONFLICT] = "c" * 40
        self.state.commits["c" * 40] = {"tree": "tree-two", "message": "two",
                                        "parents": []}
        self.state.trees["tree-two"] = {
            "docs/controls/rule-register.json": "blob-reg-b"}
        self.state.blobs["blob-reg-b"] = json.dumps(conflict).encode("utf-8")
        bad = _real_register()
        bad["rules"][0].pop("text")
        self.state.branches[BASE_BAD] = "e" * 40
        self.state.commits["e" * 40] = {"tree": "tree-bad", "message": "bad",
                                        "parents": []}
        self.state.trees["tree-bad"] = {
            "docs/controls/rule-register.json": "blob-reg-c"}
        self.state.blobs["blob-reg-c"] = json.dumps(bad).encode("utf-8")
        self.state.branches[BASE_NONE] = "d" * 40
        self.state.commits["d" * 40] = {"tree": "tree-none", "message": "none",
                                        "parents": []}
        self.state.trees["tree-none"] = {}
        self.state.branches[BASE_DOWN] = "f" * 40
        self.state.commits["f" * 40] = {"tree": "tree-down", "message": "down",
                                        "parents": []}
        self.state.trees["tree-down"] = {
            "docs/controls/rule-register.json": "blob-reg-d"}
        # a valid register behind the read: only the 500 may make it unknown
        self.state.blobs["blob-reg-d"] = json.dumps(_real_register()).encode(
            "utf-8")

    def governor_on(self, targets, down=(), **over):
        # the kit's clone, and a real branch (pushed to its remote) per base:
        # every start cuts its worktree from a commit that exists (STO-1)
        checkout, _head = self.roots.checkout()
        over.setdefault("repo_checkout", checkout)
        for document in targets:
            base = str(document.get("base_ref") or "")
            if not base or base not in self.state.branches:
                # a base the platform does not state stays absent (its read is
                # the refusal the test is about)
                continue
            old = self.state.branches.get(base)
            tree = (self.state.commits.get(old) or {}).get("tree") \
                or "tree-base"
            sha = (_head if base == adapter_doubles.BASE_REF
                   else self.roots.branch(base))
            self.state.branches[base] = sha
            self.state.commits[sha] = {"tree": tree, "message": base,
                                       "parents": []}
        governor = self.governor(targets=targets, **over)
        bases = sorted({one["base_ref"] for one in targets})
        governor._raw_code_host = _Host(self.state, governor._raw_code_host,
                                        bases, down=down)
        return governor

    def page_comments(self, governor):
        return [one for one in governor._raw_tracker.comments.get(TICKET, ())
                if "standing-rules register" in str(one.body)]

    def start(self, governor):
        report = self.tick(governor)
        self.assertEqual(len(report.dispatch["started"]), 1, report.dispatch)
        return report.dispatch["started"][0]["session_id"]

    def german_turn(self, governor, sid):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-de", {"content": [{"type": "text",
                                                "text": GERMAN}]})
        fake.finish(sid, "completed")
        self.tick(governor)
        rows = [json.loads(row["payload"]) for row in
                gov_kit.events(self.conn, "turn_check")]
        self.assertTrue(rows, "no turn was checked")
        return rows[-1]


class PerBase(Base):
    def test_two_bases_in_one_tick_one_starts_one_refuses(self):
        targets = [_target("t-1", "s7b/a", BASE_OK),
                   _target("t-2", "s7b/b", BASE_CONFLICT)]
        governor = self.governor_on(targets)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.standing["bases"][BASE_OK]["state"], "ok")
        self.assertEqual(report.standing["bases"][BASE_CONFLICT]["state"],
                         "refused")
        refused = [one for one in report.dispatch["refused"]
                   if one["target"] == "t-2"]
        self.assertEqual(refused[0]["code"], "rules_conflict", refused)
        self.assertEqual(len(self.page_comments(governor)), 1)
        second = self.tick(governor)
        self.assertEqual(len(self.page_comments(governor)), 1,
                         "the same base's condition was paged twice")
        self.assertIn("t-2", [one["target"] for one in second.dispatch["refused"]])

    def test_a_missing_register_is_none_and_starts_under_english(self):
        governor = self.governor_on([_target("t-3", "s7b/c", BASE_NONE)])
        sid = self.start(governor)
        body = self.tick(governor).standing["bases"][BASE_NONE]
        self.assertEqual(body["state"], "none", body)
        self.assertTrue(body["canary"].startswith("LANGUAGE: "), body["canary"])
        self.assertNotIn("STANDING RULES", body["canary"])
        self.assertEqual(self.page_comments(governor), [])
        self.assertTrue(self.german_turn(governor, sid)["language"]["halt"])

    def test_an_unreadable_base_is_unknown_and_refuses_by_name(self):
        governor = self.governor_on([_target("t-4", "s7b/d", BASE_ABSENT)])
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [])
        refused = [one for one in report.dispatch["refused"]
                   if one["target"] == "t-4"]
        self.assertEqual(refused[0]["code"], ifc.ADAPTER_UNKNOWN, refused)
        self.assertEqual(report.standing["bases"][BASE_ABSENT]["state"],
                         "unknown")
        self.assertEqual(self.page_comments(governor), [])

    def test_a_malformed_register_is_refused_and_paged(self):
        governor = self.governor_on([_target("t-5", "s7b/e", BASE_BAD)])
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [])
        refused = [one for one in report.dispatch["refused"]
                   if one["target"] == "t-5"]
        self.assertEqual(refused[0]["code"], "rule_register_shape", refused)
        self.assertEqual(report.standing["bases"][BASE_BAD]["state"],
                         "refused")
        self.assertEqual(len(self.page_comments(governor)), 1)

    def test_a_500_on_the_register_read_is_unknown_and_refuses(self):
        governor = self.governor_on([_target("t-6", "s7b/f", BASE_DOWN)],
                                    down=(BASE_DOWN,))
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [])
        refused = [one for one in report.dispatch["refused"]
                   if one["target"] == "t-6"]
        self.assertEqual(refused[0]["code"], ifc.ADAPTER_UNKNOWN, refused)
        self.assertEqual(report.standing["bases"][BASE_DOWN]["state"],
                         "unknown",
                         "a 500 was read as the project having no register")
        self.assertEqual(self.page_comments(governor), [])

    def test_one_project_s_unknown_does_not_stop_another_s_start(self):
        targets = [_target("t-3", "s7b/c", BASE_NONE),
                   _target("t-4", "s7b/d", BASE_ABSENT)]
        governor = self.governor_on(targets)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-3"], report.dispatch)
        self.assertEqual([one["target"] for one in report.dispatch["refused"]],
                         ["t-4"], report.dispatch)


class Languages(Base):
    def test_the_project_languages_are_the_turn_policy(self):
        governor = self.governor_on([_target("t-1", "s7b/a", BASE_OK)])
        sid = self.start(governor)
        payload = self.german_turn(governor, sid)
        self.assertFalse(payload["language"]["halt"],
                         "the base register's language was not the policy")

    def test_the_canary_is_the_register_at_the_base(self):
        governor = self.governor_on([_target("t-1", "s7b/a", BASE_OK)])
        report = self.tick(governor)
        canary = report.standing["bases"][BASE_OK]["canary"]
        self.assertTrue(canary.startswith("STANDING RULES\n"), canary)
        self.assertIn("The governed project's own rule at its base.", canary)
        self.assertIn("LANGUAGE: en, de only", canary)
        self.assertNotIn("Agent rules live only in this root", canary)


if __name__ == "__main__":
    unittest.main()
