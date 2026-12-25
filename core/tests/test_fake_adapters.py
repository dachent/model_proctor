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
import hashlib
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
        for key in ("ticket_key", "planless_key", "board_keys", "open_keys",
                    "cycle_keys", "tracker_settings", "field_name"):
            self.assertIn(key, seeds)
        self.assertGreater(len(seeds["board_keys"]), 4,
                           "a board of one page cannot show a dropped page")
        self.assertLess(len(seeds["open_keys"]), len(seeds["board_keys"]),
                        "a board with nothing finished cannot show that the "
                        "filter runs before the paging")
        self.assertEqual(len(seeds["cycle_keys"]), 2)
        self.assertIn("unknown", set(seeds["tracker_settings"].values()),
                      "the middle answer (readable, outcome not shown) is not "
                      "exercised")
        for ref in ("main", "integration/s1", "release/1.0"):
            self.assertIn(ref, host().contract_seed()["host_settings"])


class HonestTwin(unittest.TestCase):
    """Review2 S6: the adapter the suite once refused passes it, and is shipped."""

    def test_the_honest_twin_passes_the_whole_suite(self):
        summary = conformance.conform(
            "TrackerAdapter",
            conformance.load_adapter(str(FAKES / "honest_tracker.py")
                                     + ":HonestTracker"))
        self.assertEqual(summary["scenarios"], 7)

    def test_the_honest_twin_keeps_the_behaviours_that_were_refused(self):
        fake = conformance.load_adapter(
            str(FAKES / "honest_tracker.py") + ":HonestTracker")()
        self.assertGreaterEqual(fake.contract_seed()["settle_seconds"], 0.3,
                                "the late search needs a window")
        token = fake.read_plan("PROJ-1").version
        fake.publish_plan("PROJ-1", ifc.PlanView("", "d9", token),
                          token, "bvh:h-plan")
        self.assertTrue(fake.read_plan("PROJ-1").version.startswith("etag-"),
                        "the token is the platform's own")


class Board(unittest.TestCase):
    def test_every_page_of_the_board_is_read_until_an_empty_one(self):
        fake = tracker()
        seeds = fake.contract_seed()
        selection = list(seeds["board_keys"])
        seen = []
        for page in range(1, 20):
            answer = fake.list_ready({"keys": selection, "page": page,
                                      "page_size": 3})
            if not answer:
                break
            seen.extend(answer)
        self.assertEqual([ticket.key for ticket in seen],
                         list(seeds["open_keys"]))
        self.assertGreater(fake.pages_read, 1,
                           "one page is not a paged read")

    def test_the_filter_runs_before_the_paging(self):
        """A finished ticket between two open ones is filtered out, not paged."""
        fake = tracker()
        seeds = fake.contract_seed()
        first = fake.list_ready({"keys": list(seeds["board_keys"]), "page": 1,
                                 "page_size": 2})
        self.assertEqual([ticket.key for ticket in first], ["PROJ-1", "PROJ-7"],
                         "the finished PROJ-2 and PROJ-3 were paged, not filtered")
        self.assertNotIn("PROJ-2",
                         [page for served in fake.pages_served for page in served])

    def test_the_server_caps_the_page_size_and_a_short_page_is_not_the_end(self):
        """Four open keys, a cap of two, a reader that asked for three."""
        fake = tracker()
        seeds = fake.contract_seed()
        selection = list(seeds["board_keys"])
        self.assertEqual(
            [ticket.key for ticket in fake.list_ready(
                {"keys": selection, "page": 1, "page_size": 3})],
            ["PROJ-1", "PROJ-7"])
        self.assertEqual([len(page) for page in fake.pages_served], [2],
                         "the fixture served a page wider than its cap")
        second = fake.list_ready({"keys": selection, "page": 2, "page_size": 3})
        self.assertEqual([ticket.key for ticket in second], ["PROJ-4", "PROJ-8"],
                         "the rest of the board is on the next page, and a "
                         "reader that stopped at the short first page lost it")
        self.assertEqual(fake.list_ready({"keys": selection, "page": 3,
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
    def test_the_link_is_in_both_directions_and_both_are_offered(self):
        fake = tracker()
        first, second = fake.contract_seed()["cycle_keys"]
        self.assertIn(second, fake.read_ticket(first).dependencies)
        self.assertIn(first, fake.read_ticket(second).dependencies)
        offered = [ticket.key for ticket in fake.list_ready(
            {"keys": [first, second]})]
        self.assertEqual(offered, [first, second],
                         "the adapter offers the board and judges nothing: a "
                         "cycle is core/readiness.py's to refuse")


class Settings(unittest.TestCase):
    def test_a_setting_whose_outcome_is_not_shown_reads_unknown(self):
        stated = {one.name: one.state for one in tracker().read_settings()}
        self.assertEqual(stated["smart_commits_off"], "unknown")
        self.assertEqual(stated["transition_automations_off"], "present")
        for state in stated.values():
            self.assertIn(state, ifc.SETTING_STATES)

    def test_the_done_category_is_named_status_by_status(self):
        stated = {one.name: one for one in tracker().read_settings()}
        names = [line.strip() for line
                 in (stated["done_statuses"].value or "").splitlines()
                 if line.strip()]
        self.assertEqual(len(names), 2,
                         "one name for the whole category hides a transition")
        for name in names:
            self.assertEqual(stated["owner_only:" + name].state, "present",
                             f"{name} has no restriction stated")

    def test_a_rule_with_no_effect_is_stated_absent(self):
        stated = {one.name: one for one in host().read_settings("main")}
        self.assertEqual(stated["required_approvals"].state, "absent",
                         "zero approvals is no rule, and 'present' would hide it")
        self.assertEqual(stated["required_approvals"].value, "0")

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


class Plans(unittest.TestCase):
    def test_a_planless_home_is_an_answer_and_a_first_publish_uses_it(self):
        fake = tracker()
        key = fake.contract_seed()["planless_key"]
        empty = fake.read_plan(key)
        self.assertEqual((empty.locator, empty.digest, empty.body), ("", "", None))
        fake.publish_plan(key, ifc.PlanView("comment:9", "digest-1", "v1"),
                          empty.version, "bvh:first")
        self.assertEqual(fake.read_plan(key).digest, "digest-1")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.publish_plan(key, ifc.PlanView("comment:9", "digest-2", "v2"),
                              empty.version, "bvh:second")
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)

    def test_an_unknown_ticket_is_adapter_unknown_and_not_an_empty_home(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            tracker().read_plan("PROJ-404")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)


class Runs(unittest.TestCase):
    def test_two_runs_of_one_commit_keep_their_order_and_their_z(self):
        fake = host()
        seeds = fake.contract_seed()
        listed = fake.runs_for_commit(seeds["repo"], seeds["run_commit"])
        self.assertEqual([run.run_id for run in listed], list(seeds["run_ids"]))
        for run in listed:
            self.assertRegex(run.started_at, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_a_run_the_host_says_nothing_about_state_none(self):
        self.assertIsNone(ifc.RunView("run-9", "sha", "success").started_at,
                          "None is the honest 'the host does not say'")


class FieldWrite(unittest.TestCase):
    def test_the_field_holds_the_value_and_the_key_lives_in_a_note(self):
        fake = tracker()
        version = fake.read_field("PROJ-1", "assignment").version
        first = fake.set_field("PROJ-1", "assignment", "permit-1", version,
                               "bvh:a-1")
        self.assertEqual(first.read_back, "permit-1")
        self.assertEqual(fake.read_field("PROJ-1", "assignment").value, "permit-1")
        found = fake.lookup_by_key("bvh:a-1")
        self.assertEqual(found.kind, "field")
        self.assertEqual(found.body_hash,
                         hashlib.sha256(b"permit-1").hexdigest(),
                         "the hash covers the value alone")
        self.assertEqual([one.key for one in fake.read_comments("PROJ-1")],
                         ["bvh:a-1"], "the key lives in a note comment")

    def test_a_spent_key_is_refused_and_the_first_write_is_returned(self):
        fake = tracker()
        version = fake.read_field("PROJ-1", "assignment").version
        fake.set_field("PROJ-1", "assignment", "permit-1", version, "bvh:a-1")
        again = fake.set_field("PROJ-1", "assignment", "permit-1",
                               fake.read_field("PROJ-1", "assignment").version,
                               "bvh:a-1")
        self.assertEqual(again.read_back, "permit-1")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.set_field("PROJ-1", "assignment", "permit-2",
                           fake.read_field("PROJ-1", "assignment").version,
                           "bvh:a-1")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_stale_version_is_refused_and_writes_nothing(self):
        fake = tracker()
        before = fake.read_field("PROJ-1", "assignment")
        fake.set_field("PROJ-1", "assignment", "mine", before.version, "bvh:a-1")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.set_field("PROJ-1", "assignment", "theirs", before.version,
                           "bvh:a-2")
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertEqual(fake.read_field("PROJ-1", "assignment").value, "mine",
                         "a refused write changed the field")

    def test_a_field_the_adapter_will_not_write_is_refused_by_name(self):
        fake = tracker()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.set_field("PROJ-1", "estimate", "3", "0", "bvh:a-2")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("estimate", caught.exception.detail)
        with self.assertRaises(ifc.InterfaceRefused) as read:
            fake.read_field("PROJ-1", "estimate")
        self.assertEqual(read.exception.code, ifc.ADAPTER_REFUSED)

    def test_an_unknown_ticket_is_refused_not_an_empty_field(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            tracker().read_field("PROJ-404", "assignment")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)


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

    def test_the_entry_point_runs_as_it_ships(self):
        """Relative paths, the real clock, no injected stand-in, nothing else.

        The command is the one the registry runs: the shipped module, the
        shipped fake by a path relative to the repository root.
        """
        done = subprocess.run(
            [sys.executable, "core/conformance.py", "--interface",
             "TrackerAdapter", "--adapter",
             "core/tests/fakes/fake_tracker.py:FakeTracker"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["scenarios"], 7)

    def test_two_runs_of_the_entry_point_answer_the_same(self):
        first = conformance.conform("TrackerAdapter", tracker)
        second = conformance.conform("TrackerAdapter", tracker)
        self.assertEqual(first, second)

    def test_a_directory_is_not_an_adapter(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.load_adapter(f"{self.tmp}:Fake")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_an_attribute_that_is_not_callable_is_refused(self):
        module = self.tmp / "quiet.py"
        module.write_text("number = 3\n", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.load_adapter(f"{module}:number")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("not a constructible adapter", caught.exception.detail)

    def test_a_constructor_that_raises_is_one_refusal_without_a_traceback(self):
        module = self.tmp / "broken.py"
        module.write_text(
            "class BrokenTracker:\n"
            "    def __init__(self):\n"
            "        raise RuntimeError('half built')\n", encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(ENTRY), "--interface", "TrackerAdapter",
             "--adapter", f"{module}:BrokenTracker"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "adapter_refused")
        self.assertIn("RuntimeError", answer["detail"])

    def test_every_failing_point_is_named_not_only_the_first(self):
        adapter = conformance.load_adapter(f"{self.worked()}:RefusingTracker")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            conformance.conform("TrackerAdapter", adapter)
        self.assertIn("more)", caught.exception.detail,
                      "the run stopped at its first failing point")

    def test_a_skip_is_a_failure(self):
        """Zero skips: an adapter whose constructor skips is not compliant."""
        module = self.tmp / "skips.py"
        module.write_text(
            "import unittest\n"
            "\n"
            "\n"
            "class SkippingTracker:\n"
            "    def __init__(self):\n"
            "        raise unittest.SkipTest('not today')\n",
            encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(ENTRY), "--interface", "TrackerAdapter",
             "--adapter", f"{module}:SkippingTracker"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["code"], "adapter_refused")
        self.assertIn("skip", answer["detail"])

    def test_a_file_that_exits_while_it_is_imported_is_one_refusal(self):
        module = self.tmp / "exits.py"
        module.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(ENTRY), "--interface", "TrackerAdapter",
             "--adapter", f"{module}:Fake"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            cwd=str(ROOT))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "adapter_unknown")
        self.assertIn("SystemExit", answer["detail"])

    def test_the_cli_refuses_its_own_wrong_shape_with_a_code(self):
        for args in ([], ["--interface", "TrackerAdapter"],
                     ["--interface", "", "--adapter", f"{TRACKER}:FakeTracker"]):
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, str(ENTRY), *args],
                                      capture_output=True, text=True,
                                      encoding="utf-8", timeout=120,
                                      cwd=str(ROOT))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stdout + done.stderr)
                self.assertEqual(json.loads(done.stdout)["code"],
                                 "argument_missing")


class HostPins(unittest.TestCase):
    """fake_code_host behaves like a platform, or the gates tested on it lie."""

    def pr(self, fake):
        seeds = fake.contract_seed()
        base = seeds["base_ref"]
        head = "bvh/push-1"
        fake.create_branch(head, seeds["head_sha"], "bvh:c-1")
        number = fake.open_pr(head, base, "a title", "a body", "bvh:p-1")
        return number, fake.pr_state(number)

    def test_a_push_to_the_head_makes_an_old_head_unmergeable(self):
        fake = host()
        number, view = self.pr(fake)
        fake.update_branch(view.head_ref, fake.contract_seed()["head_sha"],
                           view.head_sha, "bvh:c-2")   # no move: same sha
        moved = fake._new_commit((view.head_sha,))
        fake.refs[view.head_ref] = moved
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.merge(number, view.head_sha, view.base_sha, "m", "bvh:m-1")
        self.assertEqual(caught.exception.code, ifc.HEAD_MOVED)
        self.assertEqual(fake.pr_state(number).head_sha, moved,
                         "the PR did not follow its head ref")

    def test_an_approval_is_of_a_head_and_shows_in_the_pr(self):
        fake = host()
        number, view = self.pr(fake)
        fake.approve(number, view.head_sha, "bvh:a-1")
        self.assertIn("governor", fake.pr_state(number).approvals)
        moved = fake._new_commit((view.head_sha,))
        fake.refs[view.head_ref] = moved
        self.assertEqual(fake.pr_state(number).approvals, (),
                         "the approval followed a head nobody approved")

    def test_a_merge_moves_the_base_and_happens_once(self):
        fake = host()
        number, view = self.pr(fake)
        merge_commit = fake.merge(number, view.head_sha, view.base_sha, "m",
                                  "bvh:m-1")
        self.assertEqual(fake.read_head(view.base_ref), merge_commit,
                         "the base did not move with the merge")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.merge(number, view.head_sha, view.base_sha, "m", "bvh:m-2")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertEqual(fake.pr_state(number).state, "merged")

    def test_a_second_pr_merges_on_the_base_the_first_left(self):
        fake = host()
        first, view = self.pr(fake)
        fake.merge(first, view.head_sha, view.base_sha, "m", "bvh:m-1")
        moved = fake.read_head(view.base_ref)
        second_head = "bvh/push-2"
        fresh = fake._new_commit((moved,))
        fake.refs[second_head] = fresh
        second = fake.open_pr(second_head, view.base_ref, "t", "b", "bvh:p-2")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            fake.merge(second, fresh, view.base_sha, "m", "bvh:m-2")
        self.assertEqual(caught.exception.code, ifc.BASE_MOVED)
        fake.merge(second, fresh, moved, "m", "bvh:m-3")
        self.assertEqual(fake.read_head(view.base_ref),
                         fake.pr_state(second).merge_sha,
                         "the first merge was lost from the branch")

    def test_one_key_one_pull_request(self):
        fake = host()
        seeds = fake.contract_seed()
        head = "bvh/push-1"
        fake.create_branch(head, seeds["head_sha"], "bvh:c-1")
        first = fake.open_pr(head, seeds["base_ref"], "t", "b", "bvh:once")
        again = fake.open_pr(head, seeds["base_ref"], "t", "b", "bvh:once")
        self.assertEqual(first, again, "one intent key made two pull requests")

    def test_compare_counts_the_commits_between(self):
        fake = host()
        seeds = fake.contract_seed()
        one = fake.compare(seeds["base_ref"], seeds["head_sha"])
        self.assertEqual(one.ahead, 1)
        self.assertTrue(one.up_to_date, "the base is contained in the head")
        self.assertEqual(fake.compare(seeds["head_sha"], seeds["base_ref"]).behind, 1)
        two = fake._new_commit((seeds["head_sha"],))
        self.assertEqual(fake.compare(seeds["base_ref"], two).ahead, 2)
        self.assertTrue(fake.compare(seeds["head_sha"], two).ahead == 1)
        self.assertEqual(fake.compare(two, seeds["base_sha"]).behind, 2)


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
