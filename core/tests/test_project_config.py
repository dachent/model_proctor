#!/usr/bin/env python3
"""CFG-1: the project config — one versioned shape, one validator.

What this suite pins (plan line 184, CFG-1; 5.1 R038/R042, SoT I8):

  * a config without a `project_id`, with two tracker providers, with a command
    string where argv belongs, or with a key nobody defined is refused by name —
    one test per section, so removing one section's key guard is felt;
  * nothing is accepted in silence: an id or a kind is a strict pattern with no
    space, the provider is from the closed list, numbers are finite and inside
    their bounds, a URL with credentials is refused and never echoed, and a
    selection names exactly one of keys, epic or milestone;
  * `data_policy` goes through `interfaces.validate_data_policy`, and the one
    publish key is validated there rather than refused as unknown;
  * tighten-only, in `verification` and in `policy`, with one value per setting;
  * `publish.auto_publish_generated` is false when absent, needs a profile and a
    `plan` surface when true (A11); `tracker.blocks_link` is from the closed link
    list (A24); `settings.release_refs` are full `refs/heads` names.

Every file is written under a temporary directory; the environment and the
working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import decisions  # noqa: E402
import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import project_config  # noqa: E402
import scan_engine  # noqa: E402
import timeout_stack  # noqa: E402

DOC = ROOT / "docs" / "steps" / "S-PLN-B.md"
SCHEMA_FILE = ROOT / "contracts" / "project-config.schema.json"
CLI = ROOT / "core" / "project_config.py"

_MODULE_ENV = {}


def setUpModule():
    _MODULE_ENV.clear()
    _MODULE_ENV.update(os.environ)
    _MODULE_ENV["cwd"] = os.getcwd()


def tearDownModule():
    changed = sorted(key for key in set(_MODULE_ENV) | set(os.environ)
                     if key != "cwd" and _MODULE_ENV.get(key) != os.environ.get(key))
    left = [] if os.getcwd() == _MODULE_ENV["cwd"] else ["cwd"]
    if changed or left:
        raise AssertionError("the module left its environment changed: %s"
                             % sorted(changed + left))


def valid():
    """One complete config: a fixture target, invented, no real host or key."""
    return {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "project": "DEMO"},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["DEMO-1", "DEMO-2"]},
        "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
        "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "settings": {"release_refs": ["refs/heads/release/*"]},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                        "publish": {"surfaces": ["plan"]}},
    }


class _Base(unittest.TestCase):
    def refused(self, config, code=ifc.SCHEMA_REFUSED):
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            project_config.validate(config)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception

    def accepted(self, config):
        return project_config.validate(config)


class Schema(_Base):
    def test_a_complete_config_validates(self):
        config = self.accepted(valid())
        self.assertEqual(config["project_id"], "proj-fixture")

    def test_a_config_without_a_project_id_is_refused(self):
        config = valid()
        del config["project_id"]
        self.assertIn("project_id", str(self.refused(config)))

    def test_a_config_that_is_not_an_object_is_refused(self):
        for config in (None, [], "config", 3):
            with self.subTest(config=config):
                self.refused(config)

    def test_another_schema_version_is_refused(self):
        config = valid()
        config["schema"] = "bvh.project-config/v2"
        self.assertIn("schema", str(self.refused(config)))

    def test_an_unknown_top_level_key_is_refused_by_name(self):
        config = valid()
        config["trackers"] = []
        self.assertIn("trackers", str(self.refused(config)))

    def test_an_unknown_key_under_tracker_is_refused(self):
        config = valid()
        config["tracker"]["providers"] = {}
        self.assertIn("providers", str(self.refused(config)))

    def test_an_unknown_key_under_code_is_refused(self):
        config = valid()
        config["code"]["organisation"] = "x"
        self.assertIn("organisation", str(self.refused(config)))

    def test_an_unknown_key_under_selection_is_refused(self):
        config = valid()
        config["selection"]["label"] = "x"
        self.assertIn("label", str(self.refused(config)))

    def test_an_unknown_key_under_verification_is_refused(self):
        config = valid()
        config["verification"]["retries"] = 2
        self.assertIn("retries", str(self.refused(config)))

    def test_an_unknown_key_under_plan_home_is_refused(self):
        config = valid()
        config["plan_home"]["page"] = "wiki"
        self.assertIn("page", str(self.refused(config)))

    def test_an_unknown_key_under_publish_is_refused(self):
        config = valid()
        config["publish"] = {"auto_publish_by_default": True}
        self.assertIn("auto_publish_by_default", str(self.refused(config)))

    def test_an_unknown_key_under_settings_is_refused(self):
        config = valid()
        config["settings"]["integration_refs"] = []
        self.assertIn("integration_refs", str(self.refused(config)))

    def test_an_unknown_key_under_policy_is_refused(self):
        config = valid()
        config["policy"]["merge"] = "owner"
        self.assertIn("merge", str(self.refused(config)))

    def test_an_unknown_key_in_the_publish_policy_is_refused(self):
        config = valid()
        config["data_policy"]["publish"]["threads"] = 2
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("threads", str(error))

    def test_an_object_of_the_wrong_type_says_so(self):
        for name in ("tracker", "policy", "settings"):
            with self.subTest(section=name):
                config = valid()
                config[name] = []
                with self.assertRaises(ifc.InterfaceRefused) as ctx:
                    project_config.validate(config)
                self.assertIn("must be an object", str(ctx.exception), name)
        config = valid()
        config["data_policy"] = []
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            project_config.validate(config)
        self.assertEqual(ctx.exception.code, ifc.POLICY_REFUSED)


class Names(_Base):
    def test_an_id_with_spaces_is_refused(self):
        # one project with two ids in the ledger and the leases
        config = valid()
        config["project_id"] = " proj-fixture "
        self.assertIn("not a name", str(self.refused(config)))

    def test_an_id_in_capitals_is_refused(self):
        config = valid()
        config["project_id"] = "ProjFixture"
        self.assertIn("not a name", str(self.refused(config)))

    def test_a_host_with_a_space_is_refused(self):
        config = valid()
        config["code"]["host"] = "fixture host"
        self.assertIn("code.host", str(self.refused(config)))

    def test_a_repo_that_is_not_owner_name_is_refused(self):
        config = valid()
        config["code"]["repo"] = "name-only"
        self.assertIn("code.repo", str(self.refused(config)))

    def test_a_branch_with_a_space_is_refused(self):
        config = valid()
        config["code"]["default_branch"] = "ma in"
        self.assertIn("default_branch", str(self.refused(config)))


class Url(_Base):
    def test_a_url_with_credentials_is_refused_and_not_repeated(self):
        config = valid()
        config["tracker"]["url"] = "https://someone:hunter2@tracker.invalid"
        error = self.refused(config)
        self.assertIn("carries credentials", str(error))
        self.assertNotIn("hunter2", str(error))
        self.assertNotIn("someone", str(error))

    def test_a_url_that_is_not_http_is_refused(self):
        config = valid()
        config["tracker"]["url"] = "ftp://tracker.invalid"
        self.assertIn("http(s)", str(self.refused(config)))

    def test_a_plain_https_url_is_accepted(self):
        config = valid()
        config["tracker"]["url"] = "https://tracker.invalid:8443/api"
        self.assertEqual(self.accepted(config)["tracker"]["url"],
                         "https://tracker.invalid:8443/api")


class Tracker(_Base):
    def test_two_providers_are_refused(self):
        config = valid()
        config["tracker"]["kind"] = ["jira", "bitbucket"]
        error = self.refused(config)
        self.assertIn("exactly one provider", str(error))

    def test_a_tracker_that_is_a_list_of_providers_is_refused(self):
        config = valid()
        config["tracker"] = [{"kind": "jira"}, {"kind": "bitbucket"}]
        self.assertIn("tracker", str(self.refused(config)))

    def test_a_kind_outside_the_closed_list_is_refused(self):
        for kind in ("jira ", "jira,bitbucket", "github", "Jira"):
            with self.subTest(kind=kind):
                config = valid()
                config["tracker"]["kind"] = kind
                self.refused(config)

    def test_every_listed_kind_is_accepted(self):
        for kind in project_config.TRACKER_KINDS:
            with self.subTest(kind=kind):
                config = valid()
                config["tracker"]["kind"] = kind
                self.assertEqual(self.accepted(config)["tracker"]["kind"], kind)


class Fixture(_Base):
    def test_a_fixture_target_validates_with_no_code_change(self):
        # the same validator, two different invented targets
        one = valid()
        two = valid()
        two["project_id"] = "proj-other"
        two["tracker"] = {"kind": "jira", "url": "https://board.invalid",
                          "project": "OTHER"}
        two["code"] = {"host": "another-host", "repo": "org/other"}
        two["selection"] = {"epic": "EPIC-1"}
        self.assertEqual(self.accepted(one)["tracker"]["kind"], "fixture")
        self.assertEqual(self.accepted(two)["tracker"]["kind"], "jira")


class Selection(_Base):
    def test_two_selections_are_refused(self):
        config = valid()
        config["selection"]["epic"] = "EPIC-1"
        error = self.refused(config)
        self.assertIn("exactly one", str(error))

    def test_a_selection_that_names_nothing_is_refused(self):
        config = valid()
        config["selection"] = {"keys": []}
        self.assertIn("selection", str(self.refused(config)))

    def test_an_epic_alone_is_accepted(self):
        config = valid()
        config["selection"] = {"epic": "EPIC-1"}
        self.assertEqual(self.accepted(config)["selection"]["epic"], "EPIC-1")


class PlanHome(_Base):
    def test_a_plan_home_outside_the_ticket_is_refused(self):
        config = valid()
        config["plan_home"] = {"kind": "external-doc"}
        self.assertIn("plan_home", str(self.refused(config)))

    def test_no_authors_means_nobody(self):
        for home in ({"kind": "comment"}, {"kind": "comment",
                                           "allowed_authors": []}):
            with self.subTest(home=home):
                config = valid()
                config["plan_home"] = dict(home)
                normalised = self.accepted(config)
                self.assertEqual(normalised["plan_home"]["allowed_authors"], [])
                self.assertEqual(project_config.plan_authors(normalised), ())


class Commands(_Base):
    def test_a_command_string_is_not_argv(self):
        config = valid()
        config["verification"]["trusted_commands"] = ["python -m unittest"]
        error = self.refused(config)
        self.assertIn("is a command string", str(error))

    def test_one_item_holding_a_command_line_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [["python -m unittest"]]
        error = self.refused(config)
        self.assertIn("one argument per item", str(error))

    def test_an_argv_of_one_item_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [["pytest"]]
        error = self.refused(config)
        self.assertIn("program and at least one argument", str(error))

    def test_a_plain_argv_is_accepted(self):
        config = valid()
        config["verification"]["trusted_commands"] = [
            ["python", "-m", "unittest", "discover", "-s", "core/tests"]]
        self.assertEqual(len(self.accepted(config)["verification"]
                            ["trusted_commands"]), 1)

    def test_no_trusted_command_at_all_is_refused(self):
        config = valid()
        del config["verification"]["trusted_commands"]
        self.assertIn("trusted_commands", str(self.refused(config)))


class Loosen(_Base):
    def test_a_weaker_timeout_is_refused(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = \
            timeout_stack.DEFAULT_VERIFY_TIMEOUT_S - 1
        error = self.refused(config)
        self.assertIn("verify_timeout_s", str(error))

    def test_an_infinite_timeout_is_refused(self):
        for value in (1e999, float("inf"), float("nan"), 10 ** 400):
            with self.subTest(value=repr(value)):
                config = valid()
                config["verification"]["verify_timeout_s"] = value
                self.assertIn("verify_timeout_s", str(self.refused(config)))

    def test_a_timeout_above_the_bound_is_refused(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = 10 ** 6
        self.assertIn("above", str(self.refused(config)))

    def test_a_longer_verifier_timeout_is_accepted(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = \
            timeout_stack.DEFAULT_VERIFY_TIMEOUT_S + 300
        self.assertEqual(self.accepted(config)["verification"]["verify_timeout_s"],
                         timeout_stack.DEFAULT_VERIFY_TIMEOUT_S + 300)

    def test_a_longer_stagnation_run_is_refused(self):
        config = valid()
        config["verification"]["stagnation_threshold"] = \
            decisions.STAGNATION_THRESHOLD + 1
        self.assertIn("stagnation_threshold", str(self.refused(config)))

    def test_more_dispatches_than_shipped_is_refused(self):
        config = valid()
        config["verification"]["max_dispatches"] = \
            decisions.DEFAULT_MAX_DISPATCHES + 1
        self.assertIn("max_dispatches", str(self.refused(config)))

    def test_a_lane_the_plan_does_not_have_is_refused(self):
        config = valid()
        config["verification"]["lanes"] = ["cheap", "turbo"]
        self.assertIn("lanes", str(self.refused(config)))

    def test_a_stack_that_does_not_nest_is_refused(self):
        config = valid()
        config["verification"]["dispatch_timeout_s"] = 900
        config["verification"]["grace_s"] = timeout_stack.KILL_GRACE_MAX_S + 60
        self.assertIn("grace_s", str(self.refused(config)))

    def test_a_zero_timeout_is_refused(self):
        config = valid()
        config["verification"]["dispatch_timeout_s"] = 0
        config["verification"]["grace_s"] = 30
        self.assertIn("dispatch_timeout_s", str(self.refused(config)))

    def test_a_boolean_is_not_a_timeout(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = True
        self.assertIn("verify_timeout_s", str(self.refused(config)))

    def test_a_policy_that_weakens_a_floor_is_refused(self):
        for name, value in (("max_dispatches", 99), ("verify_timeout_s", 5),
                            ("stagnation_threshold", 9)):
            with self.subTest(setting=name):
                config = valid()
                # stated once, under the policy: the floor is the only guard
                del config["verification"][name]
                config["policy"] = {name: value}
                self.assertIn("policy", str(self.refused(config)))

    def test_a_policy_that_tightens_is_accepted(self):
        # the floor stated once, under the policy: it lands in verification, so
        # the config has one value for it
        config = valid()
        del config["verification"]["max_dispatches"]
        config["policy"] = {"max_dispatches": 2}
        normalised = self.accepted(config)
        self.assertEqual(normalised["policy"]["max_dispatches"], 2)
        self.assertEqual(normalised["verification"]["max_dispatches"], 2)

    def test_one_setting_with_two_values_is_refused(self):
        config = valid()
        config["verification"]["max_dispatches"] = 2
        config["policy"] = {"max_dispatches": 1}
        error = self.refused(config)
        self.assertIn("one setting, one value", str(error))

    def test_the_same_setting_twice_with_one_value_is_accepted(self):
        config = valid()
        config["verification"]["max_dispatches"] = 2
        config["policy"] = {"max_dispatches": 2}
        self.assertEqual(self.accepted(config)["policy"]["max_dispatches"], 2)

    def test_validate_does_not_change_the_caller_s_object(self):
        config = valid()
        before = copy.deepcopy(config)
        self.accepted(config)
        self.assertEqual(config, before)


class Policy(_Base):
    def test_an_invalid_data_policy_is_refused(self):
        config = valid()
        config["data_policy"] = {"scan": "secret-engine/v1"}
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("fail_closed", str(error))

    def test_a_missing_data_policy_is_refused(self):
        config = valid()
        del config["data_policy"]
        self.refused(config)

    def test_an_unknown_policy_key_is_still_refused(self):
        config = valid()
        config["data_policy"]["publish_everywhere"] = True
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("unknown_key", str(error))
        self.assertIn("publish_everywhere", str(error))

    def test_an_unwired_scan_is_refused(self):
        config = valid()
        config["data_policy"]["scan"] = "secret-engine/v9"
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("unwired", str(error))

    def test_a_pattern_set_that_is_not_a_name_is_refused_not_a_traceback(self):
        for value in ([{}], [[]], [3]):
            with self.subTest(value=value):
                config = valid()
                config["data_policy"]["pattern_sets"] = value
                self.refused(config, code=ifc.POLICY_REFUSED)

    def test_a_publish_surface_key_is_validated(self):
        config = valid()
        config["data_policy"]["publish"] = {
            "surfaces": ["plan", "comment"], "targets": ["ticket-comment"]}
        normalised = self.accepted(config)
        self.assertEqual(project_config.publish_surfaces(normalised),
                         frozenset({"plan", "comment"}))
        self.assertTrue(project_config.may_publish(normalised, "plan"))

    def test_a_publish_surface_nobody_can_write_is_refused(self):
        config = valid()
        config["data_policy"]["publish"] = {"surfaces": ["everything"]}
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("publish", str(error))

    def test_an_absent_publish_key_opens_no_surface(self):
        config = valid()
        del config["data_policy"]["publish"]
        normalised = self.accepted(config)
        self.assertEqual(project_config.publish_surfaces(normalised), frozenset())
        self.assertFalse(project_config.may_publish(normalised, "plan"))

    def test_the_config_and_the_engine_agree_on_the_policy(self):
        config = self.accepted(valid())
        self.assertIsInstance(
            scan_engine.validate_policy(dict(config["data_policy"])), dict)
        broken = valid()
        broken["data_policy"]["fail_closed"] = "yes"
        self.refused(broken, code=ifc.POLICY_REFUSED)
        with self.assertRaises(scan_engine.PolicyRefused):
            scan_engine.validate_policy(dict(broken["data_policy"]))


class Publish(_Base):
    def test_auto_publish_is_false_when_absent(self):
        normalised = self.accepted(valid())
        self.assertIs(normalised["publish"]["auto_publish_generated"], False)
        self.assertIsNone(normalised["publish"]["credential_profile"])

    def test_auto_publish_true_without_a_profile_is_refused(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True}
        error = self.refused(config)
        self.assertIn("credential_profile", str(error))
        self.assertIn("issue-edit scope", str(error))

    def test_auto_publish_true_without_a_plan_surface_is_refused(self):
        # permission to publish what we generated, with nothing that may be
        # written, is a setting that means nothing
        config = valid()
        config["publish"] = {"auto_publish_generated": True,
                             "credential_profile": "fixture-edit-profile"}
        config["data_policy"]["publish"] = {"surfaces": ["comment"]}
        error = self.refused(config)
        self.assertIn("no 'plan' surface", str(error))

    def test_auto_publish_true_with_a_profile_and_a_plan_surface_is_accepted(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True,
                             "credential_profile": "fixture-edit-profile"}
        normalised = self.accepted(config)
        self.assertIs(normalised["publish"]["auto_publish_generated"], True)

    def test_a_string_is_not_a_boolean(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": "false"}
        self.assertIn("auto_publish_generated", str(self.refused(config)))


class Settings(_Base):
    def test_the_release_refs_are_read_from_the_config(self):
        normalised = self.accepted(valid())
        self.assertEqual(normalised["settings"]["release_refs"],
                         ["refs/heads/release/*"])

    def test_a_project_with_no_release_branch_states_it(self):
        config = valid()
        config["settings"]["release_refs"] = []
        self.assertEqual(self.accepted(config)["settings"]["release_refs"], [])

    def test_a_missing_settings_section_is_refused(self):
        config = valid()
        del config["settings"]
        self.assertIn("settings", str(self.refused(config)))

    def test_missing_release_refs_is_refused(self):
        config = valid()
        del config["settings"]["release_refs"]
        self.assertIn("release_refs", str(self.refused(config)))

    def test_refs_that_are_not_a_list_are_refused(self):
        config = valid()
        config["settings"]["release_refs"] = "refs/heads/release/*"
        self.assertIn("release_refs", str(self.refused(config)))

    def test_a_short_ref_is_refused(self):
        for ref in ("release/*", "refs/heads/release/[" , "-x",
                    "refs/heads/re lease", "refs/tags/*", "refs/heads/a/*/b"):
            with self.subTest(ref=ref):
                config = valid()
                config["settings"]["release_refs"] = [ref]
                self.assertIn("release_refs", str(self.refused(config)))

    def test_a_ref_named_twice_is_refused(self):
        config = valid()
        config["settings"]["release_refs"] = ["refs/heads/release/*",
                                              "refs/heads/release/*"]
        self.assertIn("release_refs", str(self.refused(config)))


class Blocks(_Base):
    def test_the_default_direction_is_the_inward_link(self):
        normalised = self.accepted(valid())
        self.assertEqual(normalised["tracker"]["blocks_link"], "is blocked by")
        self.assertEqual(project_config.blocks_link(normalised), "is blocked by")

    def test_a_project_may_name_the_outward_link(self):
        config = valid()
        config["tracker"]["blocks_link"] = "blocks"
        self.assertEqual(project_config.blocks_link(self.accepted(config)),
                         "blocks")

    def test_a_link_nobody_defined_is_refused(self):
        for link in ("is bloked by", "depends on", "BLOCKS"):
            with self.subTest(link=link):
                config = valid()
                config["tracker"]["blocks_link"] = link
                self.assertIn("blocks_link", str(self.refused(config)))


class WrongShape(_Base):
    """Every wrong shape is one typed refusal — never a traceback."""

    CASES = (
        ("config is a list", (), []),
        ("config is text", (), "config"),
        ("config is a number", (), 3),
        ("config is null", (), None),
        ("project_id is a number", ("project_id",), 3),
        ("tracker is a list", ("tracker",), []),
        ("tracker.kind is a number", ("tracker", "kind"), 3),
        ("tracker.kind is an object", ("tracker", "kind"), {}),
        ("verification is a list", ("verification",), []),
        ("trusted_commands is an object", ("verification", "trusted_commands"),
         {"python": ["-m"]}),
        ("trusted_commands holds null", ("verification", "trusted_commands"),
         [None]),
        ("dispatch timeout is text", ("verification", "dispatch_timeout_s"),
         "900"),
        ("lanes hold a number", ("verification", "lanes"), [1]),
        ("policy is a list", ("policy",), []),
        ("publish is a list", ("publish",), []),
        ("publish flag is text", ("publish",),
         {"auto_publish_generated": "true"}),
        ("settings is a list", ("settings",), []),
        ("release_refs holds a number", ("settings", "release_refs"), [1]),
        ("data_policy is a list", ("data_policy",), []),
        ("data_policy is text", ("data_policy",), "policy_refused"),
        ("selection.keys holds null", ("selection", "keys"), [None]),
        ("plan_home is a number", ("plan_home",), 3),
    )

    def test_every_wrong_shape_is_one_typed_refusal(self):
        for name, path, value in self.CASES:
            with self.subTest(case=name):
                config = valid()
                if not path:
                    config = value
                else:
                    target = config
                    for step in path[:-1]:
                        target = target[step]
                    target[path[-1]] = value
                with self.assertRaises(ifc.InterfaceRefused) as ctx:
                    project_config.validate(config)
                self.assertIn(ctx.exception.code,
                              (ifc.SCHEMA_REFUSED, ifc.POLICY_REFUSED), name)


class Load(_Base):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pc-"))
        self.addCleanup(_rmtree, self.tmp)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_config_file_is_read_and_validated(self):
        path = self.write("c.json", json.dumps(valid()))
        self.assertEqual(project_config.load(path)["project_id"], "proj-fixture")

    def test_an_empty_config_file_fails_with_its_counts(self):
        path = self.write("c.json", "")
        with self.assertRaises(gate_base.InputRefused) as ctx:
            project_config.load(path)
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertIn("input_empty", ctx.exception.detail)
        self.assertEqual(ctx.exception.counts["read"], 0)

    def test_a_missing_config_file_refuses(self):
        with self.assertRaises(gate_base.InputRefused) as ctx:
            project_config.load(self.tmp / "absent.json")
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertIn("input_missing", ctx.exception.detail)

    def test_a_config_that_is_not_json_refuses(self):
        path = self.write("c.json", "{not json")
        with self.assertRaises(gate_base.InputRefused):
            project_config.load(path)

    def test_a_deeply_nested_file_refuses_without_a_traceback(self):
        path = self.write("c.json", "[" * 20000 + "]" * 20000)
        with self.assertRaises((gate_base.InputRefused, ifc.InterfaceRefused)):
            project_config.load(path)

    def test_a_read_config_is_validated_like_any_other(self):
        broken = valid()
        del broken["project_id"]
        path = self.write("c.json", json.dumps(broken))
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            project_config.load(path)
        self.assertEqual(ctx.exception.code, ifc.SCHEMA_REFUSED)


class Restart(_Base):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pc-"))
        self.addCleanup(_rmtree, self.tmp)
        self.path = self.tmp / "c.json"
        self.path.write_text(json.dumps(valid()), encoding="utf-8")

    def test_loading_the_same_file_twice_gives_the_same_config(self):
        self.assertEqual(project_config.load(self.path),
                         project_config.load(self.path))

    def test_a_rewritten_file_is_read_again_not_remembered(self):
        first = project_config.load(self.path)
        changed = valid()
        changed["project_id"] = "proj-second"
        self.path.write_text(json.dumps(changed), encoding="utf-8")
        self.assertEqual(project_config.load(self.path)["project_id"],
                         "proj-second")
        self.assertEqual(first["project_id"], "proj-fixture")


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pc-"))
        self.addCleanup(_rmtree, self.tmp)

    def run_cli(self, config, name="config.json"):
        path = self.tmp / name
        path.write_text(json.dumps(config), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--config", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_a_valid_config_exits_zero(self):
        done = self.run_cli(valid())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])

    def test_the_entry_point_as_it_ships(self):
        # the shipped CLI, a relative path from the config's own folder, nothing
        # injected: what a governor runs
        done = self.run_cli(valid())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["settings"]["release_refs"],
                         ["refs/heads/release/*"])
        self.assertEqual(report["plan_home"]["allowed_authors"], ["owner"])

    def test_a_refused_config_exits_two_with_its_code(self):
        broken = valid()
        del broken["project_id"]
        done = self.run_cli(broken)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.SCHEMA_REFUSED)
        self.assertEqual(report["field"], "project_id")

    def test_a_credential_url_is_not_printed_by_the_cli(self):
        config = valid()
        config["tracker"]["url"] = "https://someone:hunter2@tracker.invalid"
        done = self.run_cli(config)
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("hunter2", done.stdout + done.stderr)

    def test_every_wrong_shape_exits_two_without_a_traceback(self):
        chosen = [case for case in WrongShape.CASES
                  if case[0] in ("config is a list", "project_id is a number",
                                 "tracker is a list", "data_policy is text")]
        self.assertEqual(len(chosen), 4)
        for name, path, value in chosen:
            with self.subTest(case=name):
                config = valid()
                if not path:
                    config = value
                else:
                    target = config
                    for step in path[:-1]:
                        target = target[step]
                    target[path[-1]] = value
                done = self.run_cli(config)
                self.assertEqual(done.returncode, 2, name + done.stdout)
                report = json.loads(done.stdout)
                if not path:
                    self.assertEqual(report["code"], "inputs_incomplete", name)
                    self.assertIn("input_shape", report["detail"], name)
                else:
                    self.assertIn(report["code"],
                                  (ifc.SCHEMA_REFUSED, ifc.POLICY_REFUSED), name)
                self.assertNotIn("Traceback", done.stdout + done.stderr, name)

    def test_a_config_missing_a_required_key_exits_two(self):
        for section, key in (("verification", "trusted_commands"),
                             ("settings", "release_refs")):
            with self.subTest(missing=key):
                config = valid()
                del config[section][key]
                done = self.run_cli(config)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                report = json.loads(done.stdout)
                self.assertEqual(report["code"], ifc.SCHEMA_REFUSED)
                self.assertIn(key, report["field"])

    def test_the_cli_twice_gives_the_same_answer(self):
        first = self.run_cli(valid())
        second = self.run_cli(valid())
        self.assertEqual(first.returncode, 0)
        self.assertEqual(first.stdout, second.stdout)


class Shape(unittest.TestCase):
    def schema(self):
        return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))

    def test_the_shipped_schema_file_names_the_same_version(self):
        schema = self.schema()
        self.assertEqual(schema["$id"], project_config.SCHEMA)
        self.assertEqual(schema["properties"]["schema"]["const"],
                         project_config.SCHEMA)
        self.assertEqual(sorted(schema["properties"]),
                         sorted(project_config.TOP_KEYS))

    def test_the_schema_is_not_believed_about_what_it_requires(self):
        schema = self.schema()
        required = set(schema["required"])
        self.assertEqual(set(project_config.TOP_KEYS) - required, {"publish"})
        for name in sorted(required):
            with self.subTest(required=name):
                config = valid()
                del config[name]
                with self.assertRaises(ifc.InterfaceRefused):
                    project_config.validate(config)

    def test_the_schema_is_not_believed_about_its_lists(self):
        schema = self.schema()
        self.assertEqual(
            tuple(schema["properties"]["tracker"]["properties"]["blocks_link"]
                  ["enum"]), tuple(project_config.BLOCKS_LINKS))
        self.assertEqual(
            tuple(schema["properties"]["tracker"]["properties"]["kind"]["enum"]),
            tuple(project_config.TRACKER_KINDS))
        self.assertEqual(
            tuple(schema["properties"]["policy"]["properties"]),
            tuple(project_config.POLICY_KEYS))
        self.assertEqual(
            tuple(schema["properties"]["data_policy"]["properties"]["publish"]
                  ["properties"]["surfaces"]["items"]["enum"]),
            tuple(scan_engine.PUBLISH_SURFACES))

    def test_the_schema_floor_matches_the_module_s_floor(self):
        verification = self.schema()["properties"]["verification"]["properties"]
        self.assertEqual(
            verification["verify_timeout_s"]["minimum"],
            timeout_stack.DEFAULT_VERIFY_TIMEOUT_S)
        self.assertEqual(verification["stagnation_threshold"]["maximum"],
                         decisions.STAGNATION_THRESHOLD)
        self.assertEqual(verification["max_dispatches"]["maximum"],
                         decisions.DEFAULT_MAX_DISPATCHES)


class Doc(unittest.TestCase):
    def test_the_four_open_points_have_an_answer(self):
        text = DOC.read_text(encoding="utf-8")
        blocks, current = {}, None
        for line in text.splitlines():
            if line.startswith("### "):
                current = line[4:].split(" ", 1)[0]
                blocks[current] = []
            elif current is not None:
                blocks[current].append(line)
        for name in ("A02", "A06", "A11", "A24"):
            self.assertIn(name, blocks, "no answer for %s" % name)
            body = " ".join(blocks[name]).strip()
            self.assertGreater(len(body), 300,
                               "%s's answer is too thin to be one" % name)


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
