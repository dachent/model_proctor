#!/usr/bin/env python3
"""CFG-2: the settings preflight, one setting and one reason at a time.

What this suite pins (plan line 185, CFG-2; 5.1 rows "Owner 2026-12-05 CFG-2",
"R24 CFG-2, MRG-4"; rulings R-S2-3 and the lead's of 2026-12-24):

  * every mandatory setting is read on `main`, on the configured `integration/*`
    refs and on every `settings.release_refs` entry of the project config, and the
    tracker's conditions once; a configured ref nobody can read is refused, never
    taken as a branch with no restrictions;
  * a mandatory setting that is **absent**, stated **not wanted**, **unreadable**
    after the retries, **drifted** since the last accepted read or readable with
    its outcome not shown (**unknown**) refuses the dispatch and names the
    setting — and the reason is its own field, so the five are counted apart;
  * **drift holds**: the baseline is the last accepted read, so a loosened
    protection keeps refusing however many ticks pass; it runs again only when
    the setting is back at that value, or a live typed owner grant covers it, and
    the refusal is back when that grant ends;
  * the tracker's done-category statuses are read from `done_statuses`, and
    **every** name it states needs its own `owner_only:<status>`;
  * an optional setting the project states as not wanted is reported with the
    state the platform actually shows beside the preference (R22: one still
    enforced reads `present`), never as enforced by the harness, and the project
    runs;
  * MRG-4's retries: a read that fails is tried again and the first good read
    wins, so one failed read does not stop dispatch; only a ref that fails every
    try is `unreadable`, and once the platform answers again dispatch returns;
  * the verdict is one `decision` event through `StateCommands.apply`, and the
    next run compares its read with that event's baseline;
  * a dispatch to a config that does not validate is refused (STO-7's own
    ruling), and the entry point runs as it ships — a relative path, the default
    clock, no injected stand-in.

The platform here is S-PLN-A's shipped fakes (`core/tests/fakes/`), with the
done-status convention the lead's ruling 4 adds stated on top of them; the
complete twin patches the four faults the fakes model. The grant legs use the
real `core/grant_register.py` on a real `control.db`.

Run: python -m unittest discover -s core/tests -v
"""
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
import state_commands  # noqa: E402
from fake_code_host import FakeCodeHost  # noqa: E402
from fake_tracker import FakeTracker  # noqa: E402

CLI = ROOT / "core" / "settings_preflight.py"
MAIN = "main"
INTEGRATION = "integration/s1"
RELEASE = "release/1.0"
PROJECT = "proj-fixture"
DATA_POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
STATUSES = "DONE\nCLOSED"


def config(**over):
    # `settings` is P1's key to add; until its validator knows it, the block is
    # carried beside the validated config (this module tolerates both shapes)
    settings = over.pop("settings", {"release_refs": [RELEASE]})
    base = {"schema": project_config.SCHEMA, "project_id": PROJECT,
            "tracker": {"kind": "fixture", "project": "PROJ"},
            "code": {"host": "fixture", "repo": "example/repo",
                     "default_branch": MAIN},
            "selection": {"keys": ["PROJ-1"]},
            "plan_home": {"kind": "comment"},
            "verification": {"trusted_commands": [["python", "-c", "pass"]]},
            "policy": {},
            "data_policy": dict(DATA_POLICY)}
    base.update(over)
    # P1 owns `settings.release_refs`: the fixture config is the shipped shape,
    # validated by the shipped validator and nothing else
    return project_config.validate(dict(base, settings=settings))


def complete(host=None, tracker=None):
    """The same platform with every CFG-2 fault patched out.

    The shipped fakes state `main` with its own two settings only, leave
    `release/1.0`'s governor approval unstated, `integration/s1`'s `unknown`, and
    the tracker's smart-commits setting `unknown`. CFG-2 asks `main` for the ref
    set as well, and the lead's ruling 4 asks the tracker for `done_statuses` and
    one `owner_only:<status>` per name.
    """
    host = host or FakeCodeHost()
    host.settings[MAIN].update({"pr_only": ("present", None),
                                "required_checks": ("present", "required: 2"),
                                "no_force_push": ("present", None),
                                "no_deletion": ("present", None),
                                "governor_approval": ("present", "required: 1")})
    for ref in (INTEGRATION, RELEASE):
        host.settings[ref]["governor_approval"] = ("present", "required: 1")
    tracker = tracker or FakeTracker()
    # the shipped fake already states `done_statuses` and one `owner_only:<status>`
    # per name (S-PLN-A's frozen convention); its smart-commits setting is the one
    # it states as `unknown`
    tracker.settings["smart_commits_off"] = ("present", None)
    return host, tracker


def run(host, tracker, **kwargs):
    fields = dict(integration=(INTEGRATION,))
    fields.update(kwargs)
    return settings_preflight.preflight(host, tracker, config(), **fields)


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
        one = config(settings={"release_refs": [RELEASE, "release/2.0"]})
        refs = settings_preflight.governed_refs(one, integration=(INTEGRATION,))
        self.assertEqual([kind for kind, _ in refs],
                         ["main", "integration", "release", "release"])
        self.assertEqual([ref for _, ref in refs],
                         [MAIN, INTEGRATION, RELEASE, "release/2.0"])

    def test_a_config_without_the_key_is_refused(self):
        one = config()
        del one["settings"]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(one)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("settings.release_refs", str(caught.exception))

    def test_an_empty_list_is_allowed_and_reads_no_release_ref(self):
        host, tracker = complete()
        counted = CountingHost()
        counted.settings = host.settings
        report = settings_preflight.preflight(
            counted, tracker, config(settings={"release_refs": []}),
            integration=(INTEGRATION,))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(sorted(set(counted.calls)), sorted([MAIN, INTEGRATION]))

    def test_a_ref_that_is_not_text_is_refused(self):
        # the integration refs are this module's argument, so its own guard is the
        # one the refusal comes from (P1 refuses a bad release ref even earlier)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(config(), integration=("",))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.governed_refs(config(), integration=[7])
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_baseline_of_the_wrong_shape_is_refused(self):
        for baseline in ({"main": "not a mapping"},
                         {"main": {"no_deletion": ["present"]}},
                         {"main": {"no_deletion": ["nu", None]}},
                         ["main"]):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                run(*complete(), baseline=baseline)
            self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED, baseline)

    def test_a_declaration_of_the_wrong_shape_is_refused(self):
        for declared in (5, {"head_up_to_date": True}, [""], [7]):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                run(*complete(), not_wanted=declared)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING,
                             declared)

    def test_an_unknown_declaration_is_refused_by_name(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            run(*complete(), not_wanted=("not_a_setting",))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("not_a_setting", str(caught.exception))

    def test_every_configured_ref_is_read(self):
        counted = CountingHost()
        counted.settings = complete()[0].settings
        report = run(counted, complete()[1])
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(sorted(set(counted.calls)),
                         sorted([MAIN, INTEGRATION, RELEASE]))


class Mandatory(unittest.TestCase):
    def test_absent(self):
        host, tracker = complete()
        del host.settings[RELEASE]["no_deletion"]
        report = run(host, tracker)
        self.assertFalse(report.ok)
        names = [(one.setting, one.reason, one.ref) for one in report.refused]
        self.assertEqual(names, [("no_deletion", "absent", RELEASE)])
        self.assertEqual(report.refused[0].detail["why"], "not stated")
        self.assertEqual(report.counted["absent"], 1)
        self.assertEqual(report.counted["unknown"], 0)

    def test_a_stated_absent_setting_is_refused(self):
        host, tracker = complete()
        host.settings[MAIN]["no_deletion"] = ("absent", None)
        report = run(host, tracker)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason, one.state)
                          for one in report.refused],
                         [("no_deletion", "absent", "absent")])

    def test_a_setting_nobody_read_is_the_one_that_was_absent(self):
        # D5: the read is short, and the short read is what must be named
        host, tracker = complete()
        host.settings[MAIN].pop("owner_only_merge")
        report = run(host, tracker)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason) for one in report.refused],
                         [("owner_only_merge", "absent")])

    def test_stated_not_wanted(self):
        host, tracker = complete()
        report = run(host, tracker, not_wanted=("owner_only_merge",))
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason) for one in report.refused],
                         [("owner_only_merge", "not_wanted")])
        self.assertEqual(report.counted["not_wanted"], 1)

    def test_unreadable_after_retries(self):
        counted = CountingHost(fail=(MAIN,))
        counted.settings = complete()[0].settings
        report = run(counted, complete()[1], wait=0)
        self.assertFalse(report.ok)
        names = [(one.setting, one.reason, one.ref, one.state)
                 for one in report.refused if one.reason == "unreadable"]
        self.assertEqual(names, [(name, "unreadable", MAIN, "unknown")
                                 for name in settings_preflight.stated_names(MAIN)])
        self.assertEqual(report.counted["unreadable"], len(names))
        self.assertEqual(counted.attempts[MAIN], settings_preflight.MAX_TRIES)

    def test_a_configured_ref_no_read_answers_is_refused(self):
        # the config names a release branch the host does not know: UNKNOWN,
        # refused, and the branch is named
        host, tracker = complete()
        one = config(settings={"release_refs": [RELEASE, "release/gone"]})
        report = settings_preflight.preflight(host, tracker, one,
                                              integration=(INTEGRATION,),
                                              wait=0)
        self.assertFalse(report.ok)
        self.assertEqual(sorted(set((one_.ref, one_.state)
                                    for one_ in report.refused)),
                         [("release/gone", "unknown")])

    def test_the_complete_twin_runs(self):
        host, tracker = complete()
        report = run(host, tracker)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.refused, ())
        self.assertTrue(settings_preflight.refuse_or_run(
            host, tracker, config(), integration=(INTEGRATION,)).ok)


class Drift(unittest.TestCase):
    def loosened(self):
        host, tracker = complete()
        accepted = run(host, tracker)
        self.assertTrue(accepted.ok, accepted.as_dict())
        self.assertTrue(accepted.baseline)
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner and admins")
        return host, tracker, accepted

    def test_a_loosened_setting_refuses_and_stays_refused(self):
        host, tracker, accepted = self.loosened()
        one = run(host, tracker, baseline=accepted.baseline)
        self.assertFalse(one.ok)
        self.assertEqual([(one_.setting, one_.reason) for one_ in one.refused],
                         [("owner_only_merge", "drifted")])
        self.assertEqual(one.refused[0].detail["was"], "owner")
        # a second tick: the refused read did NOT become the baseline
        two = run(host, tracker, baseline=one.baseline)
        self.assertFalse(two.ok)
        self.assertEqual([(one_.setting, one_.reason) for one_ in two.refused],
                         [("owner_only_merge", "drifted")])
        self.assertEqual(two.baseline, accepted.baseline)

    def test_a_restored_setting_runs_again(self):
        host, tracker, accepted = self.loosened()
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner")
        report = run(host, tracker, baseline=accepted.baseline)
        self.assertTrue(report.ok, report.as_dict())

    def real_grants(self, root, scope, expires_at, activated_at=None):
        """One owner grant in the real register, and the register that reads it.

        `activated_at` is the clock the grant is recorded and activated on; the
        register handed back reads the real clock, so a grant that ended since is
        found expired where a consumer would look for it.
        """
        root.mkdir(parents=True, exist_ok=True)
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

    def test_a_typed_grant_covers_it_and_its_expiry_brings_the_refusal_back(self):
        root = Path(tempfile.mkdtemp(prefix="spfg-"))
        self.addCleanup(shutil.rmtree, root, True)
        host, tracker, accepted = self.loosened()
        live = self.real_grants(root / "live", "settings:main:owner_only_merge",
                                "2031-01-01T00:00:00")
        report = run(host, tracker, baseline=accepted.baseline, grants=live)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual([(one.setting, one.grant_id) for one in report.granted],
                         [("owner_only_merge", "grant-settings-1")])
        # the granted run did not move the baseline: when the grant ends the
        # refusal is back
        self.assertEqual(report.baseline, accepted.baseline)
        expired = self.real_grants(root / "ended",
                                   "settings:main:owner_only_merge",
                                   "2026-12-01T00:00:00",
                                   activated_at="2026-11-30T00:00:00")
        after = run(host, tracker, baseline=report.baseline, grants=expired)
        self.assertFalse(after.ok)
        self.assertEqual([(one.setting, one.reason) for one in after.refused],
                         [("owner_only_merge", "drifted")])

    def test_a_grant_does_not_cover_an_absent_setting(self):
        root = Path(tempfile.mkdtemp(prefix="spfg-"))
        self.addCleanup(shutil.rmtree, root, True)
        host, tracker = complete()
        accepted = run(host, tracker)
        host.settings[MAIN]["no_deletion"] = ("absent", None)
        grants = self.real_grants(root, "settings:main:no_deletion",
                                  "2031-01-01T00:00:00")
        report = run(host, tracker, baseline=accepted.baseline, grants=grants)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason) for one in report.refused],
                         [("no_deletion", "absent")])


class Tracker(unittest.TestCase):
    def test_every_done_status_needs_its_own_restriction(self):
        host, tracker = complete()
        del tracker.settings["owner_only:Won't Do"]
        report = run(host, tracker)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason, one.ref)
                          for one in report.refused],
                         [("owner_only:Won't Do", "absent", "")])

    def test_done_statuses_that_name_nothing_is_absent(self):
        host, tracker = complete()
        tracker.settings["done_statuses"] = ("present", "\n \n")
        report = run(host, tracker)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason) for one in report.refused],
                         [("done_statuses", "absent")])

    def test_the_trackers_conditions_are_read_and_named(self):
        host, tracker = complete()
        tracker.settings["smart_commits_off"] = ("unknown", None)
        report = run(host, tracker)
        self.assertFalse(report.ok)
        self.assertEqual([(one.setting, one.reason, one.ref)
                          for one in report.refused],
                         [("smart_commits_off", "unknown", "")])

    def test_a_tracker_nobody_can_read_is_unreadable_not_clean(self):
        class Deaf(FakeTracker):
            def read_settings(self):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_settings",
                                           ifc.ADAPTER_UNKNOWN, "403")

        host, _ = complete()
        report = run(host, Deaf(), wait=0)
        self.assertFalse(report.ok)
        self.assertEqual([(one.reason, one.ref) for one in report.refused],
                         [("unreadable", "")] * 3)


class Optional(unittest.TestCase):
    def test_a_stated_not_wanted_setting_is_reported_and_the_project_runs(self):
        host, tracker = complete()
        host.settings[INTEGRATION]["head_up_to_date"] = ("present", "required")
        report = run(host, tracker, not_wanted=("head_up_to_date",))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(len(report.optional), 1)
        entry = report.optional[0]
        self.assertEqual(entry.setting, "head_up_to_date")
        self.assertEqual(entry.preference, "not wanted")
        self.assertEqual(entry.state, "present")
        self.assertEqual(entry.value, "required")
        text = json.dumps(report.as_dict())
        self.assertIn("stated preference", text)
        self.assertNotIn("enforced by the harness", text)
        self.assertNotIn("absent", json.dumps(report.as_dict()["optional"]))

    def test_an_optional_setting_nobody_stated_is_not_reported(self):
        host, tracker = complete()
        host.settings[INTEGRATION]["native_merge_queue"] = ("absent", None)
        report = run(host, tracker)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.optional, ())

    def test_an_optional_setting_nobody_read_is_unknown(self):
        host, tracker = complete()
        report = run(host, tracker, not_wanted=("integration_ref_creation",))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.optional[0].state, "unknown")


class Release(unittest.TestCase):
    def test_one_failed_read_does_not_stop_dispatch(self):
        counted = CountingHost(fail=(MAIN,), fail_times=1)
        counted.settings = complete()[0].settings
        report = run(counted, complete()[1], wait=0)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(counted.calls.count(MAIN), 2)
        self.assertEqual(report.tries[MAIN], 2)

    def test_dispatch_returns_with_the_first_good_read(self):
        counted = CountingHost(fail=(INTEGRATION,), fail_times=0)
        counted.settings = complete()[0].settings
        tracker = complete()[1]
        refused = run(counted, tracker, wait=0)
        self.assertFalse(refused.ok)
        counted.fail = set()
        report = run(counted, tracker, wait=0)
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.tries[INTEGRATION], 1)


class Config(unittest.TestCase):
    def test_dispatch_to_an_invalid_config_is_refused(self):
        host, tracker = complete()
        broken = dict(config())
        broken["tracker"] = {"kind": ["fixture", "other"]}
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.refuse_or_run(host, tracker, broken,
                                             integration=(INTEGRATION,))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("tracker.kind", str(caught.exception))

    def test_a_refusal_names_its_setting(self):
        host, tracker = complete()
        del host.settings[MAIN]["no_direct_push"]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            settings_preflight.refuse_or_run(host, tracker, config(),
                                             integration=(INTEGRATION,))
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("no_direct_push", str(caught.exception))
        self.assertIn(MAIN, str(caught.exception))
        self.assertEqual(caught.exception.report.refused[0].reason, "absent")


class Record(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="spf-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.db = self.root / "control.db"
        self.spool = self.root / "spool"
        self.state = self.root / "state"
        self.spool.mkdir()
        self.state.mkdir()
        ledger_module.Ledger.create(self.db).close()

    def commands(self, host, tracker):
        handlers = settings_preflight.SettingsHandlers(
            host, tracker, config(), integration=(INTEGRATION,))
        commands = state_commands.StateCommands(self.db, self.spool, self.state,
                                                handlers=handlers.mapping())
        self.addCleanup(commands.close)
        return commands

    def request(self, payload=None, rid="00000000000000000001-r001"):
        return ifc.StateRequest(request_id=rid, sid="sid-pln",
                                verb="settings_preflight", register_revision=0,
                                payload=payload or {"project_id": PROJECT},
                                requested_at="2026-12-24T00:00:00")

    def test_the_verdict_is_one_event_and_drift_holds_across_ticks(self):
        host, tracker = complete()
        commands = self.commands(host, tracker)
        first = commands.apply(self.request())
        self.assertTrue(first.ok, first)
        self.assertTrue(first.payload["ok"], first.payload)
        self.assertEqual(first.payload["counted"], dict.fromkeys(
            settings_preflight.REASONS, 0))
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner and admins")
        second = commands.apply(self.request(rid="00000000000000000002-r002"))
        self.assertTrue(second.ok, second)
        self.assertFalse(second.payload["ok"])
        self.assertEqual([(one["setting"], one["reason"])
                          for one in second.payload["refused"]],
                         [("owner_only_merge", "drifted")])
        third = commands.apply(self.request(rid="00000000000000000003-r003"))
        self.assertFalse(third.payload["ok"], third.payload)
        self.assertEqual(third.payload["counted"]["drifted"], 1)
        rows = ledger_module.Ledger.open(self.db).events("settings_preflight",
                                                         PROJECT)
        self.assertEqual(len(rows), 3)
        self.assertEqual([row.kind for row in rows], ["decision"] * 3)
        self.assertTrue(rows[0].payload["ok"])
        self.assertEqual(rows[1].payload["baseline"], rows[0].payload["baseline"])
        self.assertEqual(rows[2].payload["baseline"], rows[0].payload["baseline"])

    def test_the_baseline_survives_a_restart(self):
        # a second governor process on the same store reads the baseline from the
        # ledger, so a change made across the restart is still drift
        host, tracker = complete()
        first = self.commands(host, tracker)
        self.assertTrue(first.apply(self.request()).payload["ok"])
        first.close()
        host.settings[MAIN]["owner_only_merge"] = ("present", "owner and admins")
        second = self.commands(host, tracker)
        answer = second.apply(self.request(rid="00000000000000000009-r009"))
        self.assertTrue(answer.ok, answer)
        self.assertFalse(answer.payload["ok"])
        self.assertEqual([(one["setting"], one["reason"])
                          for one in answer.payload["refused"]],
                         [("owner_only_merge", "drifted")])

    def test_a_request_without_a_project_is_refused(self):
        commands = self.commands(*complete())
        answer = commands.apply(self.request({"tries": 1}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)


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
        self.assertEqual(report["baseline"]["main"]["owner_only_merge"],
                         ["present", "stated"])

    def test_a_wrong_shaped_input_is_refused(self):
        for change in ({"read": {"main": "not a list"}},
                       {"tracker": None},
                       {"refs": []}):
            document = self.document()
            document.update(change)
            done = self.run_cli(document, name="bad.json")
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["code"],
                             ifc.SCHEMA_REFUSED, change)


if __name__ == "__main__":
    unittest.main()
