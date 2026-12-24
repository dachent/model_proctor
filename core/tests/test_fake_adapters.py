#!/usr/bin/env python3
"""TRK-2's fake adapters, and the shipped entry point that puts them on trial.

Two directions, because a conformance run that cannot fail is decoration:

  * the fake `TrackerAdapter` and the fake `CodeHost` under `core/tests/fakes/`
    pass the frozen suite through `core/conformance.py`, in `implemented` mode,
    with zero skips — and the rules the suite holds a scenario for are shown on
    the fake itself (more than one page read, a link in both directions, a
    setting stated `unknown`, a replayed field write refused);
  * an adapter that refuses every call fails that run, and the entry point
    answers with its code: `adapter_refused`, `adapter_unknown` for a spec it
    cannot import, `argument_missing` for a spec with no attribute and for a name
    that is not a frozen interface.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))   # the fakes, by path

import conformance  # noqa: E402
import interfaces as ifc  # noqa: E402

FAKES = ROOT / "core" / "tests" / "fakes"
TRACKER = FAKES / "fake_tracker.py"
HOST = FAKES / "fake_code_host.py"
ENTRY = ROOT / "core" / "conformance.py"
READY = ("PROJ-1", "PROJ-7", "PROJ-8")

REFUSING = '''
import interfaces


class RefusingTracker:
    """Every call refuses: the shape a half-built adapter has."""

    def __getattr__(self, name):
        def refuse(*args, **kwargs):
            raise interfaces.InterfaceRefused("TrackerAdapter", name,
                                              interfaces.ADAPTER_UNKNOWN)
        return refuse
'''


def tracker():
    return conformance.load_adapter(str(TRACKER) + ":FakeTracker")()


def host():
    return conformance.load_adapter(str(HOST) + ":FakeCodeHost")()


class Suite(unittest.TestCase):
    """The fake passes the frozen suite: row 7 of S-PLN's acceptance."""

    def test_the_fake_passes_every_case(self):
        for interface, path, attr in (("TrackerAdapter", TRACKER, "FakeTracker"),
                                      ("CodeHost", HOST, "FakeCodeHost")):
            with self.subTest(interface=interface):
                summary = conformance.conform(
                    interface, conformance.load_adapter(f"{path}:{attr}"))
                self.assertTrue(summary["scenarios"],
                                f"{interface} has no scenario: the pass would "
                                "prove nothing about its rules")
                self.assertEqual(summary["calls"], summary["methods"])

    def test_the_fake_fills_the_seed_the_scenarios_read(self):
        seeds = tracker().contract_seed()
        for key in ("ticket_key", "ready_keys", "cycle_keys",
                    "tracker_settings", "field_name"):
            self.assertIn(key, seeds)
        self.assertGreater(len(seeds["ready_keys"]), 2,
                           "a board of one page cannot show a dropped page")
        self.assertEqual(len(seeds["cycle_keys"]), 2)
        self.assertIn("unknown", set(seeds["tracker_settings"].values()),
                      "the middle answer (readable, outcome not shown) is not "
                      "exercised")
        for ref in ("main", "integration/s1", "release/1.0"):
            self.assertIn(ref, host().contract_seed()["host_settings"])


class Pagination(unittest.TestCase):
    def test_every_page_is_read_until_an_empty_one(self):
        fake = tracker()
        seeds = fake.contract_seed()
        selection = list(seeds["ready_keys"]) + list(seeds["cycle_keys"])
        seen = []
        for page in range(1, 20):
            answer = fake.list_ready({"keys": selection, "page": page,
                                      "page_size": 3})
            if not answer:
                break
            seen.extend(answer)
        self.assertEqual([ticket.key for ticket in seen],
                         list(seeds["ready_keys"]))
        self.assertGreater(fake.pages_read, 1,
                           "one page is not a paged read")

    def test_the_server_caps_the_page_size_and_a_short_page_is_not_the_end(self):
        """Three ready keys, a cap of two, a reader that asked for three."""
        fake = tracker()
        self.assertEqual(fake.list_ready({"keys": list(READY), "page": 1,
                                          "page_size": 3})[0].key, "PROJ-1")
        self.assertEqual([len(page) for page in fake.pages_served], [2],
                         "the fixture served a page wider than its cap")
        second = fake.list_ready({"keys": list(READY), "page": 2, "page_size": 3})
        self.assertEqual([ticket.key for ticket in second], ["PROJ-8"],
                         "the rest of the board is on the next page, and a "
                         "reader that stopped at the short first page lost it")
        self.assertEqual(fake.list_ready({"keys": list(READY), "page": 3,
                                          "page_size": 3}), [],
                         "the read ends on an empty page")

    def test_a_page_below_one_or_a_size_below_one_is_refused(self):
        for query in ({"keys": list(READY), "page": 0},
                      {"keys": list(READY), "page": 1, "page_size": 0}):
            with self.subTest(query=query):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    tracker().list_ready(query)
                self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)


class Cycle(unittest.TestCase):
    def test_the_link_is_in_both_directions_and_nothing_in_it_is_ready(self):
        fake = tracker()
        first, second = fake.contract_seed()["cycle_keys"]
        self.assertIn(second, fake.read_ticket(first).dependencies)
        self.assertIn(first, fake.read_ticket(second).dependencies)
        self.assertEqual(fake.list_ready({"keys": [first, second]}), [])


class Settings(unittest.TestCase):
    def test_a_setting_whose_outcome_is_not_shown_reads_unknown(self):
        stated = {one.name: one.state for one in tracker().read_settings()}
        self.assertEqual(stated["smart_commits_off"], "unknown")
        self.assertEqual(stated["owner_only_done"], "present")
        for state in stated.values():
            self.assertIn(state, ifc.SETTING_STATES)

    def test_a_ref_the_host_does_not_know_is_refused_not_unfettered(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host().read_settings("release/9.9")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_the_release_branch_has_its_own_restrictions(self):
        stated = {one.name: one.state for one in host().read_settings("release/1.0")}
        self.assertEqual(stated["pr_only"], "present")
        self.assertNotIn("governor_approval", stated,
                         "the fixture's release branch is the ref whose set "
                         "differs; a copy of the integration set is not a read")


class FieldWrite(unittest.TestCase):
    def test_a_replayed_assignment_is_refused_and_the_first_is_found(self):
        fake = tracker()
        first = fake.set_field("PROJ-1", "assignment", "permit-1", "bvh:a-1")
        again = fake.set_field("PROJ-1", "assignment", "permit-1", "bvh:a-1")
        self.assertEqual(again.remote_id, first.remote_id)
        self.assertEqual(fake.lookup_by_key("bvh:a-1").remote_id, first.remote_id)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.set_field("PROJ-1", "assignment", "permit-2", "bvh:a-1")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_field_the_adapter_will_not_write_is_refused_by_name(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            tracker().set_field("PROJ-1", "estimate", "3", "bvh:a-2")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("estimate", caught.exception.detail)


class Refusals(unittest.TestCase):
    """The entry point's three refusals, each shown."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-conformance-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp,
                                                           ignore_errors=True))

    def worked(self):
        worked = self.tmp / "worked.py"
        worked.write_text(REFUSING, encoding="utf-8")
        return worked

    def test_an_adapter_that_fails_the_suite_is_refused(self):
        adapter = conformance.load_adapter(f"{self.worked()}:RefusingTracker")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.conform("TrackerAdapter", adapter)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("refused (adapter_unknown)", caught.exception.detail)

    def test_a_spec_with_no_attribute_is_argument_missing(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.load_adapter(str(TRACKER))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_file_that_is_not_there_is_adapter_unknown(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.load_adapter(str(self.tmp / "no-such.py:Fake"))
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_an_attribute_that_is_not_there_is_adapter_unknown(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.load_adapter(f"{TRACKER}:NoSuchAdapter")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_a_name_that_is_not_a_frozen_interface_is_argument_missing(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.conform("Tracker", tracker)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_the_cli_names_its_code_and_exits_non_zero(self):
        done = subprocess.run(
            [sys.executable, str(ENTRY), "--interface", "TrackerAdapter",
             "--adapter", f"{self.worked()}:RefusingTracker"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 1, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "adapter_refused")
        self.assertFalse(answer["ok"])

    def test_the_cli_passes_the_shipped_fake(self):
        done = subprocess.run(
            [sys.executable, str(ENTRY), "--interface", "CodeHost",
             "--adapter", f"{HOST}:FakeCodeHost"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["interface"], "CodeHost")


class NotInTheProduct(unittest.TestCase):
    def test_the_entry_point_loads_an_adapter_by_path_only(self):
        """No product module may need `core/tests` on sys.path to import a fake."""
        self.assertTrue(TRACKER.is_file())
        self.assertTrue(HOST.is_file())
        for path in (TRACKER, HOST):
            with open(path, encoding="utf-8") as handle:
                self.assertNotIn("from core.tests", handle.read())


if __name__ == "__main__":
    unittest.main()
