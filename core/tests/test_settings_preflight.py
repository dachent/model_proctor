#!/usr/bin/env python3
"""CFG-2: the settings preflight, one setting and one reason at a time.

Every ruling of the 2026-12-24 review has its scene here:

  * the baseline is per project, ref and setting (B1): a ref left out of one run
    keeps its entry, so it cannot be reset by not reading it;
  * the project id comes from the config (B2); a payload or a document that names
    another one is refused;
  * the one public call reads the baseline itself (`refuse_or_run(store, ...)`,
    B3): a missing baseline is a first read only when the store has no entry, and
    an entry that cannot be read is refused;
  * the reads happen outside every transaction and the record is one short unit
    (B4): a second writer can write while the platform is slow;
  * patterns are passed through and named (B5);
  * one ref is read once (B6);
  * an owner grant names the exact value, and a second typed act, an *accept*,
    makes the new value the baseline (B8); `done_statuses` is compared as a set;
  * a rule stated present with nothing or with zero behind it is `absent` (B9);
  * every wrong shape is one typed refusal (B7).

The platform here is S-PLN-A's shipped fakes with the done-status convention;
the store, the gate and the register are the real ones. Databases live under a
temporary directory.

Run: python -m unittest discover -s core/tests -v
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))   # the fakes, by path

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import project_config  # noqa: E402
import settings_preflight  # noqa: E402
from fake_code_host import FakeCodeHost  # noqa: E402
from fake_tracker import FakeTracker  # noqa: E402

CLI = ROOT / "core" / "settings_preflight.py"
MAIN = "refs/heads/main"
INTEGRATION = "refs/heads/integration/s1"
RELEASE = "refs/heads/release/1.0"
PROJECT = "proj-fixture"
DATA_POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


def fixture(**over):
    settings = over.pop("settings", {"release_refs": [RELEASE]})
    statuses = over.pop("statuses", {"workable": ["CODING"],
                                     "done": ["Done", "Won't Do"],
                                     "held": ["Blocked"]})
    base = {"schema": project_config.SCHEMA, "project_id": PROJECT,
            "tracker": {"kind": "fixture", "project": "PROJ",
                        "statuses": statuses},
            "code": {"host": "fixture", "repo": "example/repo",
                     "default_branch": MAIN},
            "selection": {"keys": ["PROJ-1"]},
            "plan_home": {"kind": "comment"},
            "verification": {"trusted_commands": [["python", "-c", "pass"]]},
            "policy": {},
            "data_policy": dict(DATA_POLICY)}
    base.update(over)
    # P1 owns `settings.release_refs` and `tracker.statuses`, so the fixture is
    # the shipped config shape and nothing else
    return project_config.validate(dict(base, settings=settings))


def plain():
    """The fixture as the file states it: a validated config is read-only."""
    return project_config._thaw(dict(fixture()))


SHORT = {"refs/heads/main": "main",
         "refs/heads/integration/s1": "integration/s1",
         "refs/heads/release/1.0": "release/1.0"}


def complete(host=None, tracker=None):
    """The same platform with every CFG-2 fault patched out.

    The config names full `refs/heads/...` refs (S-PLN-B's key), and the shipped
    fake states its restrictions under its own short names, so this fixture
    states them under the names the config reads — the fake's own answers, not
    another's.
    """
    host = host or FakeCodeHost()
    for full, short in SHORT.items():
        host.settings.setdefault(full, dict(host.settings.get(short, {})))
    host.settings[MAIN].update({"pr_only": ("present", None),
                                "required_checks": ("present", "required: 2"),
                                "no_force_push": ("present", None),
                                "no_deletion": ("present", None),
                                "governor_approval": ("present", "required: 1")})
    for ref in (INTEGRATION, RELEASE):
        host.settings[ref]["governor_approval"] = ("present", "required: 1")
    tracker = tracker or FakeTracker()
    tracker.settings["smart_commits_off"] = ("present", None)
    return host, tracker


class _Store(unittest.TestCase):
    """A real control.db: the one public call needs a store for its baseline."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="spf-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.db = self.root / "control.db"
        self.ledger = ledger_module.Ledger.create(self.db)
        self.addCleanup(self.ledger.close)

    def run_preflight(self, host, tracker, *, config=None, **kwargs):
        fields = dict(integration=(INTEGRATION,), wait=0)
        fields.update(kwargs)
        return settings_preflight.refuse_or_run(self.ledger, host, tracker,
                                                config or fixture(), **fields)

    def refused(self, host, tracker, **kwargs):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.run_preflight(host, tracker, **kwargs)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        return caught.exception


class Clock:
    """A wall clock that moves only when a stand-in spends a budget on the wire."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds

    def spend(self, seconds):
        self.seconds += float(seconds)

    def sleep(self, seconds):
        self.spend(seconds)


class HungHost(FakeCodeHost):
    """A code host that never answers: each exchange spends its own 30 s budget."""

    def __init__(self, clock, cost=30.0):
        FakeCodeHost.__init__(self)
        self.clock = clock
        self.cost = cost
        self.calls = []

    def read_settings(self, ref):
        self.calls.append(ref)
        self.clock.spend(self.cost)
        raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                   ifc.ADAPTER_UNKNOWN,
                                   "the exchange did not finish within %gs"
                                   % self.cost)


class HungTracker(FakeTracker):
    """The tracker half of the same dead platform."""

    def __init__(self, clock, cost=30.0):
        FakeTracker.__init__(self)
        self.clock = clock
        self.cost = cost
        self.calls = 0

    def read_settings(self):
        self.calls += 1
        self.clock.spend(self.cost)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_settings",
                                   ifc.ADAPTER_UNKNOWN,
                                   "the exchange did not finish within %gs"
                                   % self.cost)


class Deadline(_Store):
    """MRG-4 R24 (S3-N7 r15): one deadline for all tries of one reading.

    The retries alone say nothing about a host that never answers: the shipped
    transport gives every exchange 30 s of its own (`gov/http_transport.py`), so
    three tries on one governed read would spend 90 s. The clock here is the
    stand-in's, so what the reading spent is measured without waiting.
    """

    def test_a_hung_reading_stops_at_the_deadline(self):
        clock = Clock()
        host, tracker = HungHost(clock), HungTracker(clock)
        refs = settings_preflight.governed_refs(
            fixture(settings={"release_refs": [RELEASE]}),
            integration=(INTEGRATION,))
        one_reads = settings_preflight.reads(
            host, tracker, refs, tries=3, wait=1.0, sleep=clock.sleep, now=clock)
        by_ref = {one.ref: one for one in one_reads}
        self.assertEqual(by_ref[MAIN].tries, 2, by_ref[MAIN])
        self.assertTrue(by_ref[MAIN].timed_out, by_ref[MAIN])
        self.assertEqual(by_ref[MAIN].error, ifc.ADAPTER_UNKNOWN)
        self.assertIn("within 60s", by_ref[MAIN].detail, by_ref[MAIN].detail)
        # the same host is not asked for its other refs in this tick: main was
        # tried twice, the release ref never
        self.assertEqual(host.calls, [MAIN, MAIN], host.calls)
        self.assertEqual(by_ref[RELEASE].tries, 0)
        self.assertIn("not tried", by_ref[RELEASE].detail, by_ref[RELEASE])
        # the tracker is another host: read, and bounded the same way
        self.assertEqual(by_ref[settings_preflight.TRACKER].tries, 2)
        self.assertEqual(tracker.calls, 2)
        self.assertLessEqual(
            clock.seconds, 2 * settings_preflight.READING_DEADLINE_S + 2,
            "one tick spent %gs on two dead hosts" % clock.seconds)

    def test_a_host_that_answers_costs_no_time(self):
        clock = Clock()
        host, tracker = complete()
        refs = settings_preflight.governed_refs(
            fixture(settings={"release_refs": [RELEASE]}),
            integration=(INTEGRATION,))
        one_reads = settings_preflight.reads(
            host, tracker, refs, tries=3, wait=1.0, sleep=clock.sleep, now=clock)
        self.assertEqual([one.tries for one in one_reads],
                         [1] * (len(refs) + 1))
        self.assertEqual(clock.seconds, 0.0)

    def test_the_recorded_stamp_is_one_the_cadence_can_read(self):
        """A stamp the parser cannot read makes every reading due for ever.

        `gov/wiring.py` computes a reading's age with `host_log.parse_time`; the
        once-a-minute retry and the ten-minute interval are both that age.
        """
        import host_log
        report = self.run_preflight(*complete())
        row = self.ledger.connection().execute(
            "SELECT at FROM events WHERE id=?", (report.recorded,)).fetchone()
        self.assertIsNotNone(row, report.recorded)
        self.assertIsNotNone(host_log.parse_time(str(row["at"])), row["at"])


class CountingHost(FakeCodeHost):
    """The fake host, counting its settings reads and failing where told."""

    def __init__(self, fail=(), fail_times=0):
        FakeCodeHost.__init__(self)
        self.calls = []
        self.fail = set(fail)
        self.fail_times = fail_times
        self.attempts = {}

    def read_settings(self, ref):
        self.calls.append(ref)
        if ref in self.fail:
            self.attempts[ref] = self.attempts.get(ref, 0) + 1
            if self.fail_times == 0 or self.attempts[ref] <= self.fail_times:
                raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                           ifc.ADAPTER_UNKNOWN, ref)
        return FakeCodeHost.read_settings(self, ref)


class Refs(unittest.TestCase):
    def test_the_release_refs_come_from_the_config(self):
        one = fixture(settings={"release_refs": [RELEASE,
                                    "refs/heads/release/2.0"]})
        refs = settings_preflight.governed_refs(one, integration=(INTEGRATION,))
        self.assertEqual([ref for _, ref in refs],
                         [MAIN, INTEGRATION, RELEASE, "refs/heads/release/2.0"])

    def test_a_config_without_the_key_is_refused(self):
        one = plain()
        del one["settings"]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(one)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("settings.release_refs", str(caught.exception))

    def test_a_pattern_is_passed_through_and_named(self):
        # ruling B5: a pattern is the adapter's to answer for, and the refusal
        # names the pattern as it was written
        counted = CountingHost()
        counted.settings = complete()[0].settings
        counted.settings["refs/heads/release/*"] = {"no_deletion":
                                               ("present", None)}
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.preflight(counted, fixture(
                settings={"release_refs": ["refs/heads/release/*"]}))
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(counted.calls.count("refs/heads/release/*"), 1)
        self.assertIn("refs/heads/release/*", str(caught.exception))
        self.assertEqual(sorted(set(one.ref
                                    for one in caught.exception.report.refused)),
                         ["refs/heads/release/*"])

    def preflight(self, host, one, **kwargs):
        fields = dict(integration=(INTEGRATION,), wait=0)
        fields.update(kwargs)
        root = Path(tempfile.mkdtemp(prefix="spfr-"))
        self.addCleanup(shutil.rmtree, root, True)
        ledger = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(ledger.close)
        return settings_preflight.refuse_or_run(ledger, host, complete()[1], one,
                                                **fields)

    def test_one_ref_is_read_once(self):
        counted = CountingHost()
        counted.settings = complete()[0].settings
        report = self.preflight(counted, fixture(
            settings={"release_refs": [MAIN, INTEGRATION, RELEASE]}))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(counted.calls.count(MAIN), 1)
        self.assertEqual(counted.calls.count(INTEGRATION), 1)

    def test_a_ref_that_is_not_text_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(fixture(), integration=("",))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(fixture(), integration=[7])
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Mandatory(_Store):
    def test_absent(self):
        host, tracker = complete()
        del host.settings[RELEASE]["no_deletion"]
        refusal = self.refused(host, tracker)
        self.assertIn("no_deletion", str(refusal))
        self.assertEqual(refusal.report.refused[0].reason, "absent")
        self.assertEqual(refusal.report.refused[0].detail["why"], "not stated")

    def test_a_stated_absent_setting_is_refused(self):
        host, tracker = complete()
        host.settings[MAIN]["no_deletion"] = ("absent", None)
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason, one.state)
                          for one in refusal.report.refused],
                         [("no_deletion", "absent", "absent")])

    def fresh(self):
        """A store of this test's own: a value's baseline must not leak."""
        root = Path(tempfile.mkdtemp(prefix="spfv-"))
        self.addCleanup(shutil.rmtree, root, True)
        ledger = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(ledger.close)
        return ledger

    def test_a_rule_with_no_text_behind_it_is_absent(self):
        # D9: only empty text is judged here; "0" or "none" are the platform's
        # own words and are read as its answer, not guessed at
        host, tracker = complete()
        host.settings[MAIN]["required_checks"] = ("present", "")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.refuse_or_run(self.fresh(), host, tracker,
                                             fixture(),
                                             integration=(INTEGRATION,),
                                             wait=0)
        self.assertEqual([(one.setting, one.reason)
                          for one in caught.exception.report.refused],
                         [("required_checks", "absent")])
        for value in ("required: 0", "0", "none"):
            host, tracker = complete()
            host.settings[MAIN]["required_checks"] = ("present", value)
            report = settings_preflight.refuse_or_run(
                self.fresh(), host, tracker, fixture(),
                integration=(INTEGRATION,), wait=0)
            self.assertTrue(report.ok, (value, report.as_dict()))

    def test_a_setting_nobody_read_is_the_one_that_was_absent(self):
        host, tracker = complete()
        host.settings[MAIN].pop("owner_only_merge")
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("owner_only_merge", "absent")])

    def test_stated_not_wanted(self):
        host, tracker = complete()
        refusal = self.refused(host, tracker, not_wanted=("owner_only_merge",))
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("owner_only_merge", "not_wanted")])

    def test_unreadable_after_retries(self):
        counted = CountingHost(fail=(MAIN,))
        counted.settings = complete()[0].settings
        refusal = self.refused(counted, complete()[1])
        names = [(one.setting, one.reason, one.ref, one.state)
                 for one in refusal.report.refused if one.reason == "unreadable"]
        self.assertEqual(names, [(name, "unreadable", MAIN, "unknown")
                                 for name in settings_preflight.stated_names("main")])
        self.assertEqual(counted.attempts[MAIN], settings_preflight.MAX_TRIES)

    def test_a_configured_ref_no_read_answers_is_refused(self):
        host, tracker = complete()
        one = fixture(settings={"release_refs": [RELEASE,
                                    "refs/heads/release/gone"]})
        refusal = self.refused(host, tracker, config=one)
        self.assertEqual(sorted(set((entry.ref, entry.state)
                                    for entry in refusal.report.refused)),
                         [("refs/heads/release/gone", "unknown")])

    def test_the_complete_twin_runs(self):
        report = self.run_preflight(*complete())
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.refused, ())

    def test_one_failed_read_does_not_stop_dispatch(self):
        counted = CountingHost(fail=(MAIN,), fail_times=1)
        counted.settings = complete()[0].settings
        slept = []
        report = settings_preflight.refuse_or_run(
            self.ledger, counted, complete()[1], fixture(),
            integration=(INTEGRATION,), wait=2.5, sleep=slept.append)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.tries[MAIN], 2)
        self.assertEqual(slept, [2.5])

    def test_the_retries_fit_inside_a_minute(self):
        for tries, wait in ((3, 31), (4, 30), (2, 61)):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                settings_preflight.reads(complete()[0], complete()[1],
                                         ((("main"), MAIN),), tries=tries,
                                         wait=wait, sleep=lambda seconds: None)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING,
                             (tries, wait))

    def test_a_read_that_names_one_setting_twice_is_unreadable(self):
        class Twice(FakeCodeHost):
            def read_settings(self, ref):
                stated = FakeCodeHost.read_settings(self, ref)
                return list(stated) + [stated[0]]

        host, tracker = complete()
        twice = Twice()
        twice.settings = host.settings
        refusal = self.refused(twice, tracker)
        self.assertEqual(sorted(set(one.reason for one in refusal.report.refused)),
                         ["unreadable"])

    def test_a_value_that_is_not_text_is_unreadable(self):
        class Odd(FakeCodeHost):
            def read_settings(self, ref):
                stated = FakeCodeHost.read_settings(self, ref)
                if ref != MAIN:
                    return stated
                return [ifc.SettingView(one.name, one.state, 5)
                        if one.name == "no_deletion" else one
                        for one in stated]

        host, tracker = complete()
        odd = Odd()
        odd.settings = host.settings
        refusal = self.refused(odd, tracker)
        self.assertEqual([(one.ref, one.reason)
                          for one in refusal.report.refused],
                         [(MAIN, "unreadable")] *
                         len(settings_preflight.stated_names("main")))


class Drift(_Store):
    def accepted(self, host, tracker):
        return self.run_preflight(host, tracker)

    def loosened(self):
        host, tracker = complete()
        first = self.accepted(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner and admins")
        return host, tracker, first

    def test_a_loosened_setting_refuses_and_stays_refused(self):
        host, tracker, first = self.loosened()
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("owner_only_merge", "drifted")])
        self.assertEqual(refusal.report.refused[0].detail["was"], "owner")
        again = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason)
                          for one in again.report.refused],
                         [("owner_only_merge", "drifted")])
        self.assertEqual(again.report.baseline, first.baseline)

    def test_a_refused_run_creates_no_entry(self):
        # D1: a first read is recorded in a run that is OK; a refused run moves
        # nothing, not even a setting that had no entry before
        host, tracker = complete()
        del host.settings[MAIN]["no_deletion"]
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("no_deletion", "absent")])
        self.assertEqual(refusal.report.baseline, {})
        rows = self.ledger.events(settings_preflight.ENTITY, PROJECT)
        self.assertEqual(rows[-1].payload["baseline"], {})

    def unreadable_entry(self, ledger, project=PROJECT):
        """One event of this kind whose payload carries no baseline."""
        ledger.append(
            ledger.connection(),
            ifc.Event(event_id="foreign-%d" % len(
                ledger.events(settings_preflight.ENTITY, project)),
                      kind="decision",
                      entity_type=settings_preflight.ENTITY,
                      entity_id=project, at="2026-12-24T00:00:09",
                      payload={"ok": False, "note": "a foreign writer"}),
            ledger.current_revision(ledger.connection(),
                                    settings_preflight.ENTITY, project))
        return ledger.events(settings_preflight.ENTITY, project)[-1].event_id

    def entry_accept(self, event_id):
        return self.real_grant("baseline:" + event_id, "2031-01-01T00:00:00")

    def grants_for(self, scopes):
        """One register holding every scope, each an owner's own act."""
        root = Path(tempfile.mkdtemp(prefix="spfm-"))
        self.addCleanup(shutil.rmtree, root, True)
        store = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(store.close)
        register = grant_register.AuthorityRegister(store)
        for number, scope in enumerate(scopes):
            grant_id = "grant-%d" % number
            register.record_grant(ifc.Grant(
                grant_id=grant_id, scope=scope, state="pending",
                source_id="github:comment:%d" % (9100 + number),
                source_kind="owner_comment", expires_at="2031-01-01T00:00:00"))
            register.activate_grant(grant_id)
        return register

    def test_the_entry_accept_judges_against_the_last_readable_baseline(self):
        # E1: the accept frees only the unreadable ENTRY; the run is judged
        # against the newest readable baseline before it, so a drift is refused
        host, tracker = complete()
        first = self.run_preflight(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        freed = self.unreadable_entry(self.ledger)
        host.settings[MAIN]["owner_only_merge"] = ("present", "everyone")
        refusal = self.refused(host, tracker, grants=self.entry_accept(freed))
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("owner_only_merge", "drifted")])
        self.assertEqual(refusal.report.refused[0].detail["was"], "owner")

    def test_with_no_readable_baseline_the_accept_names_the_list(self):
        # E1: no readable baseline at all — the settings now in force are listed
        # and the accept must name that list's digest
        host, tracker = complete()
        freed = self.unreadable_entry(self.ledger)
        refusal = self.refused(host, tracker, grants=self.entry_accept(freed))
        self.assertEqual(refusal.report.refused[0].setting, "in force")
        detail = refusal.report.refused[0].detail
        self.assertTrue(detail.get("in_force"))
        self.assertIn("baseline:", detail["accept_scope"])
        self.assertIn(settings_preflight.value_digest(
            "in force", detail["in_force_text"]), detail["accept_scope"])
        # both acts: the entry freed, and the list accepted
        both = self.grants_for(["baseline:" + freed, detail["accept_scope"]])
        report = self.run_preflight(host, tracker, grants=both)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(sorted(report.baseline), sorted(
            [MAIN, INTEGRATION, RELEASE, ""]))

    def test_a_ref_left_out_keeps_its_baseline(self):
        # ruling B1: a ref not read this run keeps its entry, so leaving it out
        # cannot reset what was accepted
        host, tracker = complete()
        first = self.run_preflight(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        host.settings[RELEASE]["required_checks"] = ("present", "required: 1")
        without = plain()
        without["settings"]["release_refs"] = []
        report = settings_preflight.refuse_or_run(
            self.ledger, host, tracker, without, integration=(INTEGRATION,),
            wait=0)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.baseline[RELEASE]["required_checks"],
                         first.baseline[RELEASE]["required_checks"])
        again = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason, one.ref)
                          for one in again.report.refused],
                         [("required_checks", "drifted", RELEASE)])

    def test_a_value_the_register_cannot_hold_still_gets_a_scope(self):
        # D2: the scope carries a digest, so a status list over several lines (or
        # a non-ASCII name) has a grant an owner can actually record
        host, tracker = complete()
        first = self.run_preflight(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        statuses = "Done\nDropped\nWon't Do"
        tracker.settings["done_statuses"] = ("present", statuses)
        tracker.settings["owner_only:Dropped"] = ("present", "owner only")
        refusal = self.refused(host, tracker)
        entry = refusal.report.refused[0]
        self.assertEqual(entry.setting, "done_statuses")
        accept_scope = entry.detail["accept_scope"]
        raw = "settings.accept:tracker:done_statuses@" + statuses
        root = Path(tempfile.mkdtemp(prefix="spfd-"))
        self.addCleanup(shutil.rmtree, root, True)
        store = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(store.close)
        register = grant_register.AuthorityRegister(store)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            register.record_grant(ifc.Grant(
                grant_id="grant-raw", scope=raw, state="pending",
                source_id="github:comment:9002", source_kind="owner_comment",
                expires_at="2031-01-01T00:00:00"))
        self.assertIn(caught.exception.code, (ifc.ARGUMENT_MISSING,
                                              ifc.SCHEMA_REFUSED))
        register.record_grant(ifc.Grant(
            grant_id="grant-digest", scope=accept_scope, state="pending",
            source_id="github:comment:9003", source_kind="owner_comment",
            expires_at="2031-01-01T00:00:00"))
        register.activate_grant("grant-digest")
        report = self.run_preflight(host, tracker, grants=register)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.granted[0].kind_of_grant,
                         settings_preflight.ACCEPT)

    def test_a_restored_setting_runs_again(self):
        host, tracker, first = self.loosened()
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner")
        report = self.run_preflight(host, tracker)
        self.assertTrue(report.ok, report.as_dict())

    def real_grant(self, scope, expires_at, activated_at=None):
        root = Path(tempfile.mkdtemp(prefix="spfg-"))
        self.addCleanup(shutil.rmtree, root, True)
        store = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(store.close)
        clock = (lambda: activated_at) if activated_at else None
        recorder = grant_register.AuthorityRegister(store, clock=clock)
        recorder.record_grant(ifc.Grant(
            grant_id="grant-settings-1", scope=scope, state="pending",
            source_id="github:comment:9001", source_kind="owner_comment",
            expires_at=expires_at))
        recorder.activate_grant("grant-settings-1")
        return grant_register.AuthorityRegister(store)

    def test_a_grant_names_the_exact_value(self):
        host, tracker, first = self.loosened()
        wrong = self.real_grant(
            settings_preflight.scope_of(settings_preflight.COVER, MAIN,
                                        "owner_only_merge", "owner"),
            "2031-01-01T00:00:00")
        refusal = self.refused(host, tracker, grants=wrong)
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("owner_only_merge", "drifted")])

    def test_a_grant_covers_the_value_and_its_expiry_brings_the_refusal_back(self):
        host, tracker, first = self.loosened()
        live = self.real_grant(
            settings_preflight.scope_of(settings_preflight.COVER, MAIN,
                                        "owner_only_merge", "owner and admins"),
            "2031-01-01T00:00:00")
        report = self.run_preflight(host, tracker, grants=live)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual([(one.setting, one.kind_of_grant, one.value)
                          for one in report.granted],
                         [("owner_only_merge", settings_preflight.COVER,
                           "owner and admins")])
        self.assertEqual(report.baseline, first.baseline)
        ended = self.real_grant(
            settings_preflight.scope_of(settings_preflight.COVER, MAIN,
                                        "owner_only_merge", "owner and admins"),
            "2026-12-01T00:00:00", activated_at="2026-11-30T00:00:00")
        self.refused(host, tracker, grants=ended)

    def test_an_accept_makes_the_new_value_the_baseline(self):
        host, tracker, first = self.loosened()
        accepted = self.real_grant(
            settings_preflight.scope_of(settings_preflight.ACCEPT, MAIN,
                                        "owner_only_merge", "owner and admins"),
            "2031-01-01T00:00:00")
        report = self.run_preflight(host, tracker, grants=accepted)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.granted[0].kind_of_grant,
                         settings_preflight.ACCEPT)
        self.assertEqual(report.baseline[MAIN]["owner_only_merge"],
                         ["present", "owner and admins"])
        # and it stays accepted: the next run has nothing to refuse
        again = self.run_preflight(host, tracker)
        self.assertTrue(again.ok, again.as_dict())

    def test_a_tightening_is_refused_and_then_accepted(self):
        # D10: a stricter value is a change like any other — refused, then the
        # owner's accept makes it the baseline
        host, tracker = complete()
        first = self.run_preflight(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        host.settings[MAIN]["required_checks"] = ("present", "required: 3")
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason)
                          for one in refusal.report.refused],
                         [("required_checks", "drifted")])
        accepted = self.real_grant(
            settings_preflight.scope_of(settings_preflight.ACCEPT, MAIN,
                                        "required_checks", "required: 3"),
            "2031-01-01T00:00:00")
        report = self.run_preflight(host, tracker, grants=accepted)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.baseline[MAIN]["required_checks"],
                         ["present", "required: 3"])
        again = self.run_preflight(host, tracker)
        self.assertTrue(again.ok, again.as_dict())


class Tracker(_Store):
    def test_every_done_status_needs_its_own_restriction(self):
        host, tracker = complete()
        del tracker.settings["owner_only:Won't Do"]
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason, one.ref)
                          for one in refusal.report.refused],
                         [("owner_only:Won't Do", "absent", "")])

    def test_done_statuses_are_compared_as_a_set(self):
        host, tracker = complete()
        first = self.run_preflight(host, tracker)
        self.assertTrue(first.ok, first.as_dict())
        statuses = tracker.settings["done_statuses"][1]
        tracker.settings["done_statuses"] = (
            "present", "\n".join(reversed(statuses.splitlines())))
        report = self.run_preflight(host, tracker)
        self.assertTrue(report.ok, report.as_dict())

    def test_the_platforms_done_statuses_must_be_the_configs(self):
        host, tracker = complete()
        report = self.run_preflight(host, tracker)
        self.assertTrue(report.ok, report.as_dict())
        tracker.settings["done_statuses"] = (
            "present", "\n".join(("Done", "Won't Do", "Dropped")))
        tracker.settings["owner_only:Dropped"] = ("present", "owner only")
        refusal = self.refused(host, tracker)
        self.assertIn("done_statuses", str(refusal))
        self.assertEqual(refusal.report.refused[0].reason, "drifted")
        self.assertIn("Dropped", str(refusal.report.refused[0].detail["why"]))

    def test_a_config_without_the_statuses_is_refused(self):
        host, tracker = complete()
        one = plain()
        del one["tracker"]["statuses"]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.run_preflight(host, tracker, config=one)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("tracker.statuses", str(caught.exception))

    def test_done_statuses_that_name_nothing_is_absent(self):
        host, tracker = complete()
        tracker.settings["done_statuses"] = ("present", "\n \n")
        refusal = self.refused(host, tracker)
        self.assertIn("done_statuses", str(refusal))

    def test_the_trackers_conditions_are_read_and_named(self):
        host, tracker = complete()
        tracker.settings["smart_commits_off"] = ("unknown", None)
        refusal = self.refused(host, tracker)
        self.assertEqual([(one.setting, one.reason, one.ref)
                          for one in refusal.report.refused],
                         [("smart_commits_off", "unknown", "")])

    def test_a_tracker_nobody_can_read_is_unreadable_not_clean(self):
        class Deaf(FakeTracker):
            def read_settings(self):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_settings",
                                           ifc.ADAPTER_UNKNOWN, "403")

        host, _ = complete()
        refusal = self.refused(host, Deaf())
        self.assertEqual([(one.reason, one.ref) for one in refusal.report.refused],
                         [("unreadable", "")] * 3)


class Optional(_Store):
    def test_a_stated_not_wanted_setting_is_reported_and_the_project_runs(self):
        host, tracker = complete()
        host.settings[INTEGRATION]["head_up_to_date"] = ("present", "required")
        report = self.run_preflight(host, tracker,
                                    not_wanted=("head_up_to_date",))
        self.assertTrue(report.ok, report.as_dict())
        entry = report.optional[0]
        self.assertEqual((entry.setting, entry.preference, entry.state),
                         ("head_up_to_date", "not wanted", "present"))
        text = json.dumps(report.as_dict())
        self.assertIn("stated preference", text)
        self.assertNotIn("enforced by the harness", text)

    def test_an_optional_setting_nobody_stated_is_not_reported(self):
        host, tracker = complete()
        host.settings[INTEGRATION]["native_merge_queue"] = ("absent", None)
        report = self.run_preflight(host, tracker)
        self.assertEqual(report.optional, ())


class Store(_Store):
    def test_the_project_id_comes_from_the_config(self):
        # B2: a document that names another project is refused, and the verdict
        # is filed under the config's id
        host, tracker = complete()
        report = self.run_preflight(host, tracker)
        self.assertEqual(report.project_id, PROJECT)
        rows = self.ledger.events(settings_preflight.ENTITY, PROJECT)
        self.assertEqual(len(rows), 1)
        for name in (None, ["proj"], 7, ""):
            broken = plain()
            broken["project_id"] = name
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                settings_preflight.refuse_or_run(self.ledger, host, tracker,
                                                 broken,
                                                 integration=(INTEGRATION,),
                                                 wait=0)
            self.assertIn(caught.exception.code,
                          (ifc.SCHEMA_REFUSED, ifc.ARGUMENT_MISSING), name)

    def test_a_baseline_that_cannot_be_read_is_refused(self):
        host, tracker = complete()
        self.run_preflight(host, tracker)
        self.ledger.append(
            self.ledger.connection(),
            ifc.Event(event_id="broken-baseline", kind="decision",
                      entity_type=settings_preflight.ENTITY, entity_id=PROJECT,
                      at="2026-12-24T00:00:01",
                      payload={"baseline": "not an object"}),
            self.ledger.current_revision(self.ledger.connection(),
                                         settings_preflight.ENTITY, PROJECT))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.run_preflight(host, tracker)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("baseline", str(caught.exception))

    def test_the_reads_happen_outside_the_transaction(self):
        # B4: the platform is read with no lock held, so the store can be written
        # by someone else meanwhile
        conn = self.ledger.connection()
        seen = []

        class Watching(FakeCodeHost):
            def read_settings(self, ref):
                seen.append(conn.in_transaction)
                return FakeCodeHost.read_settings(self, ref)

        host, tracker = complete()
        watching = Watching()
        watching.settings = host.settings
        report = self.run_preflight(watching, tracker)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(seen, [False] * 3)

    def test_a_baseline_that_moves_under_the_run_is_stale(self):
        host, tracker = complete()
        self.run_preflight(host, tracker)

        class Moving(FakeCodeHost):
            def read_settings(self, ref):
                moving_ledger.append(
                    moving_ledger.connection(),
                    ifc.Event(event_id="moved-1", kind="decision",
                              entity_type=settings_preflight.ENTITY,
                              entity_id=PROJECT, at="2026-12-24T00:00:01",
                              payload={"baseline": {
                                  "main": {"no_deletion": ["absent", None]}}}),
                    moving_ledger.current_revision(
                        moving_ledger.connection(),
                        settings_preflight.ENTITY, PROJECT))
                return FakeCodeHost.read_settings(self, ref)

        moving_ledger = self.ledger
        moving = Moving()
        moving.settings = host.settings
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.run_preflight(moving, tracker)
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="spfcli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(os.chdir, os.getcwd())

    def document(self, absent=None):
        settings = {"no_direct_push": "present", "owner_only_merge": "present",
                    "pr_only": "present", "required_checks": "present",
                    "no_force_push": "present", "no_deletion": "present",
                    "governor_approval": "present"}
        read = {}
        for ref in (MAIN, INTEGRATION, RELEASE):
            rows = {name: {"state": state, "value": "stated"}
                    for name, state in settings.items()}
            if absent and absent[0] == ref:
                del rows[absent[1]]
            read[ref] = [dict(name=name, **row) for name, row in
                         sorted(rows.items())]
        return {"schema": settings_preflight.SCHEMA, "project_id": PROJECT,
                "refs": {"main": MAIN, "integration": [INTEGRATION],
                         "release": [RELEASE]},
                "read": read,
                "tracker": [
                    {"name": "done_statuses", "state": "present",
                     "value": "Done"},
                    {"name": "owner_only:Done", "state": "present",
                     "value": "owner only"},
                    {"name": "transition_automations_off", "state": "present",
                     "value": None},
                    {"name": "smart_commits_off", "state": "present",
                     "value": None}],
                "not_wanted": []}

    def run_cli(self, document, name="input.json"):
        path = self.tmp / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--input", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_a_missing_setting_exits_one_with_its_code(self):
        done = self.run_cli(self.document(absent=(RELEASE, "no_deletion")))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.POLICY_REFUSED)
        self.assertIn("no_deletion", report["detail"])
        self.assertIn(RELEASE, report["detail"])

    def test_the_complete_twin_exits_zero(self):
        done = self.run_cli(self.document())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["baseline"][MAIN]["owner_only_merge"],
                         ["present", "stated"])

    def test_every_wrong_shape_is_one_typed_refusal(self):
        # the shipped entry point, called in process: ten shapes, one refusal each
        cases = ({"not_wanted": 5}, {"not_wanted": {"x": 1}},
                 {"baseline": []}, {"baseline": 0},
                 {"project_id": ["x"]}, {"project_id": None},
                 {"read": {"main": "not a list"}}, {"tracker": None},
                 {"refs": []}, {"schema": "bvh.nope/v1"})
        for change in cases:
            document = self.document()
            document.update(change)
            path = self.tmp / "bad.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = settings_preflight.main(["--input", str(path)])
            self.assertEqual(code, 1, (change, out.getvalue()))
            self.assertIn("code", json.loads(out.getvalue()), change)


if __name__ == "__main__":
    unittest.main()
