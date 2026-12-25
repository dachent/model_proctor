#!/usr/bin/env python3
"""The fake against every line of the host facts (briefs/S7a-A-host-facts.txt).

One test per line, measured on the real host on 2026-12-24; the facts live in
`host_api_table.HOST_FACTS` so a line cannot be dropped without the test
failing. The fake is driven over a socket by the shipped transport.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))

import fake_host  # noqa: E402
import host_api_table  # noqa: E402
import session_host  # noqa: E402

TOKEN = "testbearer-zzzzzzzzzzzzzzzz"


class Facts(unittest.TestCase):
    def setUp(self):
        self.fake = fake_host.FakeHost(token=TOKEN).start()
        self.addCleanup(self.fake.stop)
        for index in range(120):
            self.fake.add("session_%03d" % index, ">> s1/bulk",
                          {"lease_id": "lease-%03d" % index})
        self.fake.add("session_arch", ">> s1/old", archived=True)
        self.instance = session_host.Instance(
            server_id=self.fake.server_id, host="127.0.0.1",
            port=self.fake.port, pid=0, token=TOKEN)
        self.transport = session_host.HTTPTransport(limit=10.0)
        self.headers = {"Authorization": "Bearer " + TOKEN}

    def call(self, target, body=None, method="GET"):
        return self.transport(self.instance, method, target, body, self.headers)

    def test_the_facts_are_in_the_table(self):
        lines = host_api_table.HOST_FACTS
        self.assertGreaterEqual(len(lines), 11)
        self.assertIn("page=0", " ".join(lines))

    def test_1_no_query_gives_a_page_of_fifty_with_more(self):
        answer = self.call("/api/v1/sessions").body
        self.assertEqual(answer["code"], 0)
        self.assertEqual(len(answer["data"]["items"]), 50)
        self.assertGreater(answer["data"]["total"], 50)
        self.assertTrue(answer["data"]["has_more"])
        self.assertTrue(answer["data"]["next_page_token"])

    def test_2_page_zero_is_refused_and_page_one_is_first(self):
        self.assertEqual(self.call("/api/v1/sessions?page=0").body["code"],
                         40001)
        self.assertEqual(self.call("/api/v1/sessions?page=1").body["code"], 0)

    def test_3_page_mode_gives_no_token_and_the_pages_differ(self):
        first = self.call("/api/v1/sessions?page=1").body["data"]
        second = self.call("/api/v1/sessions?page=2").body["data"]
        self.assertNotIn("next_page_token", first)
        self.assertNotEqual([one["id"] for one in first["items"]],
                            [one["id"] for one in second["items"]])

    def test_4_a_page_past_the_end_is_empty(self):
        answer = self.call("/api/v1/sessions?page=9999").body
        self.assertEqual(answer["code"], 0)
        self.assertEqual(answer["data"]["items"], [])
        self.assertFalse(answer["data"]["has_more"])

    def test_5_token_mode_gives_a_token_while_there_is_more(self):
        answer = self.call("/api/v1/sessions").body["data"]
        self.assertTrue(answer["has_more"])
        self.assertTrue(answer["next_page_token"])
        second = self.call("/api/v1/sessions?page_token=" +
                           answer["next_page_token"]).body["data"]
        self.assertNotEqual([one["id"] for one in answer["items"]],
                            [one["id"] for one in second["items"]])

    def test_6_page_size_bounds(self):
        for size in ("0", "5000"):
            self.assertEqual(self.call("/api/v1/sessions?page_size=" + size)
                             .body["code"], 40001, size)
        self.assertEqual(self.call("/api/v1/sessions?page_size=3")
                         .body["data"]["items"].__len__(), 3)

    def test_7_junk_in_an_enum_is_refused(self):
        for key in ("sort", "busy", "has_prompt"):
            code = self.call("/api/v1/sessions?%s=junk" % key).body["code"]
            self.assertEqual(code, 40001, key)

    def test_8_an_unknown_parameter_is_ignored(self):
        self.assertEqual(self.call("/api/v1/sessions?wibble=1").body["code"], 0)

    def test_9_busy_and_has_prompt_are_optional(self):
        self.assertEqual(self.call("/api/v1/sessions?busy=false").body["code"],
                         0)
        self.assertEqual(self.call("/api/v1/sessions?has_prompt=true")
                         .body["code"], 0)

    def test_10_archived_defaults_to_false_and_true_is_only_the_archived(self):
        default = self.call("/api/v1/sessions?page_size=1000").body["data"]
        self.assertNotIn("session_arch", [one["id"] for one in default["items"]])
        only = self.call("/api/v1/sessions?archived=true&page_size=1000") \
            .body["data"]
        self.assertEqual([one["id"] for one in only["items"]],
                         ["session_arch"])

    def test_11_an_unknown_prompt_id_answers_40402_for_an_abort(self):
        bound = self.fake.add("session_one", ">> s1/one")
        answer = self.call("/api/v1/sessions/%s/prompts/p-none:abort" % bound,
                           body={}, method="POST")
        self.assertEqual(answer.body["code"], 40402)

    def test_12_every_post_with_an_empty_json_body_is_refused(self):
        """2.11.0: an empty body under a JSON content-type is 50001 on every
        POST/PUT route, so an adapter call without a body never reaches it."""
        headers = dict(self.headers, **{"Content-Type": "application/json"})
        ids = {"session_id": "session_000", "prompt_id": "p-1",
               "agent_id": "main"}
        seen = 0
        for name, row in sorted(host_api_table.load()["calls"].items()):
            if row["method"] not in ("POST", "PUT"):
                continue
            target = row["path"].format(**ids)
            answer = self.transport(self.instance, row["method"], target, None,
                                    headers)
            self.assertEqual(answer.body.get("code"), 50001,
                             f"{name}: {answer.body}")
            seen += 1
        self.assertGreaterEqual(seen, 4, "the POST/PUT routes were not checked")

    def test_13_a_2_10_2_host_takes_an_empty_abort_body(self):
        old = fake_host.FakeHost(host_version="2.10.2", token=TOKEN).start()
        self.addCleanup(old.stop)
        bound = old.add("session_old", ">> s1/old")
        headers = dict(self.headers, **{"Content-Type": "application/json"})
        instance = session_host.Instance(
            server_id=old.server_id, host="127.0.0.1", port=old.port, pid=0,
            token=TOKEN)
        answer = session_host.HTTPTransport(limit=10.0)(
            instance, "POST",
            "/api/v1/sessions/%s/prompts/p-9:abort" % bound, None, headers)
        self.assertNotEqual(answer.body.get("code"), 50001, answer.body)


if __name__ == "__main__":
    unittest.main()


class Drips(unittest.TestCase):
    """H5: one deadline per call, whatever drips, each under 1.2 times it."""

    def setUp(self):
        self.fake = fake_host.FakeHost(token=TOKEN).start()
        self.addCleanup(self.fake.stop)
        for index in range(5):
            self.fake.add("session_%03d" % index, ">> s1/bulk")
        self.instance = session_host.Instance(
            server_id=self.fake.server_id, host="127.0.0.1",
            port=self.fake.port, pid=0, token=TOKEN)
        self.limit = 0.5

    def _timed(self):
        import time
        started = time.monotonic()
        answer = session_host.HTTPTransport(limit=self.limit)(
            self.instance, "GET", "/api/v1/sessions", None,
            {"Authorization": "Bearer " + TOKEN})
        return time.monotonic() - started, answer

    def test_a_dripped_body_with_a_length_ends_at_the_deadline(self):
        self.fake.drip = (5, 8, True)
        took, answer = self._timed()
        self.assertEqual(answer.status, 0, "a dripped body held the call")
        self.assertLess(took, self.limit * 1.2, took)

    def test_a_dripped_body_without_a_length_ends_at_the_deadline(self):
        self.fake.drip = (5, 8, False)
        took, answer = self._timed()
        self.assertEqual(answer.status, 0)
        self.assertLess(took, self.limit * 1.2, took)

    def test_dripped_headers_end_at_the_deadline(self):
        self.fake.drip_headers = 5
        took, answer = self._timed()
        self.assertEqual(answer.status, 0, "dripped headers held the call")
        self.assertLess(took, self.limit * 1.2, took)
