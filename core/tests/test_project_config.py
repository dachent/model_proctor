#!/usr/bin/env python3
"""CFG-1: the project config — one versioned shape, one validator.

What this suite pins (plan line 184, CFG-1; 5.1 R038/R042, SoT I8):

  * a config without a `project_id`, with two tracker providers, with a command
    string where argv belongs, or with a key nobody defined is refused by name;
  * `data_policy` is validated through `interfaces.validate_data_policy`, so a
    config and an outbound write cannot disagree: an invalid policy, an unwired
    scan and an unknown key still refuse, and the one publish key is validated
    rather than refused as unknown;
  * tighten-only: a value that loosens a shipped default — a shorter verifier
    budget, a longer stagnation run, more dispatches, a lane the plan does not
    have, a timeout stack that does not nest — is refused, and every floor is
    read from the module that owns it;
  * `publish.auto_publish_generated` is false when absent and names a credential
    profile when true (A11); `tracker.blocks_link` defaults to the inward link
    (A24);
  * a second fixture project validates with no code change, and the step
    document answers A02, A06, A11 and A24 (R24).

Every file here is written under a temporary directory, and the environment and
the working directory are left as the module found them.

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
    left = []
    if os.getcwd() != _MODULE_ENV["cwd"]:
        left.append("cwd")
    if changed or left:
        raise AssertionError("the module left its environment changed: %s"
                             % sorted(changed + left))


def valid():
    """One complete config: a fixture target, invented, no real host or key."""
    return {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture-tracker", "url": "https://tracker.invalid",
                    "project": "DEMO"},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["DEMO-1", "DEMO-2"]},
        "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
        "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "policy": {"merge": "owner"},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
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

    def test_an_empty_project_id_is_refused(self):
        config = valid()
        config["project_id"] = "   "
        self.assertIn("project_id", str(self.refused(config)))

    def test_a_config_that_is_not_an_object_is_refused(self):
        for config in (None, [], "config", 3):
            with self.subTest(config=config):
                self.refused(config)

    def test_another_schema_version_is_refused(self):
        config = valid()
        config["schema"] = "bvh.project-config/v2"
        self.assertIn("schema", str(self.refused(config)))

    def test_an_unknown_key_is_refused_by_name(self):
        config = valid()
        config["trackers"] = []
        self.assertIn("trackers", str(self.refused(config)))

    def test_a_selection_that_selects_nothing_is_refused(self):
        config = valid()
        config["selection"] = {"keys": []}
        self.assertIn("selection", str(self.refused(config)))

    def test_a_plan_home_outside_the_ticket_is_refused(self):
        config = valid()
        config["plan_home"] = {"kind": "external-doc"}
        self.assertIn("plan_home", str(self.refused(config)))

    def test_the_policy_is_an_object(self):
        config = valid()
        config["policy"] = "owner merges"
        self.assertIn("policy", str(self.refused(config)))


class Tracker(_Base):
    def test_two_providers_are_refused(self):
        config = valid()
        config["tracker"]["kind"] = ["jira", "bitbucket"]
        error = self.refused(config)
        self.assertIn("tracker.kind", str(error))
        self.assertIn("exactly one provider", str(error))

    def test_a_second_tracker_block_is_refused(self):
        config = valid()
        config["tracker"]["providers"] = {"jira": {}, "bitbucket": {}}
        self.assertIn("providers", str(self.refused(config)))

    def test_a_tracker_that_is_a_list_of_providers_is_refused(self):
        config = valid()
        config["tracker"] = [{"kind": "jira"}, {"kind": "bitbucket"}]
        self.assertIn("tracker", str(self.refused(config)))

    def test_a_tracker_without_a_kind_is_refused(self):
        config = valid()
        del config["tracker"]["kind"]
        self.assertIn("kind", str(self.refused(config)))


class Fixture(_Base):
    def test_a_fixture_target_validates_with_no_code_change(self):
        # the same validator, two different invented targets: nothing in the
        # module names a provider, so onboarding one is a config-only act
        one = valid()
        two = valid()
        two["project_id"] = "proj-other"
        two["tracker"] = {"kind": "other-tracker", "url": "https://board.invalid",
                          "project": "OTHER"}
        two["code"] = {"host": "another-host", "repo": "org/other"}
        two["selection"] = {"epic": "EPIC-1"}
        self.assertEqual(self.accepted(one)["tracker"]["kind"], "fixture-tracker")
        self.assertEqual(self.accepted(two)["tracker"]["kind"], "other-tracker")


class Commands(_Base):
    def test_a_command_string_is_not_argv(self):
        config = valid()
        config["verification"]["trusted_commands"] = ["python -m unittest"]
        error = self.refused(config)
        self.assertIn("trusted_commands", str(error))
        self.assertIn("is a command string", str(error))

    def test_an_argv_list_validates(self):
        config = valid()
        config["verification"]["trusted_commands"] = [
            ["python", "-m", "unittest", "discover", "-s", "core/tests"]]
        self.assertEqual(len(self.accepted(config)["verification"]
                            ["trusted_commands"]), 1)

    def test_an_empty_argv_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [[]]
        self.assertIn("trusted_commands", str(self.refused(config)))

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
        self.assertIn(str(timeout_stack.DEFAULT_VERIFY_TIMEOUT_S), str(error))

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

    def test_a_shorter_stagnation_run_is_accepted(self):
        config = valid()
        config["verification"]["stagnation_threshold"] = 2
        self.assertEqual(
            self.accepted(config)["verification"]["stagnation_threshold"], 2)

    def test_more_dispatches_than_shipped_is_refused(self):
        config = valid()
        config["verification"]["max_dispatches"] = \
            decisions.DEFAULT_MAX_DISPATCHES + 1
        self.assertIn("max_dispatches", str(self.refused(config)))

    def test_a_lane_the_plan_does_not_have_is_refused(self):
        config = valid()
        config["verification"]["lanes"] = ["cheap", "turbo"]
        self.assertIn("lanes", str(self.refused(config)))

    def test_a_subset_of_the_lanes_is_accepted(self):
        config = valid()
        config["verification"]["lanes"] = ["substantial"]
        self.assertEqual(self.accepted(config)["verification"]["lanes"],
                         ["substantial"])

    def test_a_stack_that_does_not_nest_is_refused(self):
        config = valid()
        config["verification"]["dispatch_timeout_s"] = 900
        config["verification"]["grace_s"] = timeout_stack.KILL_GRACE_MAX_S + 60
        self.assertIn("grace_s", str(self.refused(config)))

    def test_a_stack_that_nests_is_accepted(self):
        config = valid()
        config["verification"]["dispatch_timeout_s"] = 900
        config["verification"]["grace_s"] = 30
        self.assertEqual(self.accepted(config)["verification"]["grace_s"], 30)

    def test_a_boolean_is_not_a_timeout(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = True
        self.assertIn("verify_timeout_s", str(self.refused(config)))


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

    def test_a_publish_surface_key_is_validated(self):
        # the key the plan puts in `data_policy` (line 178) is read, not refused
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
        normalised = self.accepted(valid())
        self.assertEqual(project_config.publish_surfaces(normalised), frozenset())
        self.assertFalse(project_config.may_publish(normalised, "plan"))

    def test_the_config_and_the_engine_agree_on_the_policy(self):
        # one validator: what the config accepted is what the engine accepts,
        # and what it refused the engine refuses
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

    def test_auto_publish_true_with_a_profile_is_accepted(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True,
                             "credential_profile": "fixture-edit-profile"}
        normalised = self.accepted(config)
        self.assertIs(normalised["publish"]["auto_publish_generated"], True)

    def test_a_string_is_not_a_boolean(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": "false"}
        self.assertIn("auto_publish_generated", str(self.refused(config)))


class Blocks(_Base):
    def test_the_default_direction_is_the_inward_link(self):
        normalised = self.accepted(valid())
        self.assertEqual(normalised["tracker"]["blocks_link"],
                         project_config.DEFAULT_BLOCKS_LINK)
        self.assertEqual(project_config.blocks_link(normalised),
                         project_config.DEFAULT_BLOCKS_LINK)
        self.assertEqual(project_config.DEFAULT_BLOCKS_LINK, "is blocked by")

    def test_a_project_may_name_its_own_blocking_link(self):
        config = valid()
        config["tracker"]["blocks_link"] = "is blocked by"
        self.assertEqual(project_config.blocks_link(self.accepted(config)),
                         "is blocked by")

    def test_an_empty_blocking_link_is_refused(self):
        config = valid()
        config["tracker"]["blocks_link"] = ""
        self.assertIn("blocks_link", str(self.refused(config)))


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
        self.assertEqual(ctx.exception.counts["failed"], 1)

    def test_a_missing_config_file_refuses(self):
        with self.assertRaises(gate_base.InputRefused) as ctx:
            project_config.load(self.tmp / "absent.json")
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertIn("input_missing", ctx.exception.detail)
        self.assertEqual(ctx.exception.counts["read"], 0)

    def test_a_config_that_is_not_json_refuses(self):
        path = self.write("c.json", "{not json")
        with self.assertRaises(gate_base.InputRefused) as ctx:
            project_config.load(path)
        self.assertFalse(ctx.exception.counts["read"] == 1
                         and ctx.exception.code == "input_ok")

    def test_a_read_config_is_validated_like_any_other(self):
        broken = valid()
        del broken["project_id"]
        path = self.write("c.json", json.dumps(broken))
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            project_config.load(path)
        self.assertEqual(ctx.exception.code, ifc.SCHEMA_REFUSED)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pc-"))
        self.addCleanup(_rmtree, self.tmp)

    def run_cli(self, config):
        path = self.tmp / "c.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--config", str(path)],
                              capture_output=True, text=True, timeout=120)

    def test_a_valid_config_exits_zero(self):
        done = self.run_cli(valid())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["project_id"], "proj-fixture")

    def test_a_refused_config_names_its_code(self):
        broken = valid()
        del broken["project_id"]
        done = self.run_cli(broken)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.SCHEMA_REFUSED)
        self.assertEqual(report["field"], "project_id")


class Shape(unittest.TestCase):
    def test_the_shipped_schema_file_names_the_same_version(self):
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        self.assertEqual(schema["$id"], project_config.SCHEMA)
        self.assertEqual(schema["properties"]["schema"]["const"],
                         project_config.SCHEMA)
        # every top-level key the module knows is described, and back
        self.assertEqual(sorted(schema["properties"]),
                         sorted(project_config.TOP_KEYS))

    def test_every_top_level_key_is_required_or_named_optional(self):
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        required = set(schema["required"])
        for name in ("schema", "project_id", "tracker", "code", "selection",
                     "plan_home", "verification", "policy", "data_policy"):
            self.assertIn(name, required)
        self.assertEqual(set(project_config.TOP_KEYS) - required, {"publish"})


class Doc(unittest.TestCase):
    def test_the_four_open_points_have_an_answer(self):
        text = DOC.read_text(encoding="utf-8")
        blocks = {}
        current = None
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
