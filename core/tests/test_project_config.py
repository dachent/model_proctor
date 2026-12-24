#!/usr/bin/env python3
"""CFG-1: the project config — one versioned shape, one validator.

The second review's rulings (2026-12-24):

  * R1 states are the project's own: `tracker.statuses` with workable, done and
    held, closed lists, workable and done never empty, no text in two lists.
  * R2 one link meaning and one function for the adapter (`adapter_link`).
  * R5 keys are the provider's shape; every pattern is a `fullmatch`, and a text
    with a trailing newline, a leading or trailing space, or a lone surrogate is
    refused wherever it sits — one test sends each through every text field.
  * R9 argv is a list of one or more texts, the first not empty; an item may hold
    a space; a control character or an empty first item is refused.
  * R10 a secret is refused anywhere in the config, before anything else looks at
    it, and never printed: the value appears in no message, output or store.
  * R3 a validated config is a `Validated`, a value only this module makes.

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
                    "project": "DEMO",
                    "statuses": {"workable": ["CODING", "READY"],
                                 "done": ["DONE"],
                                 "held": ["BLOCKED"]}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["A-1", "A-2"]},
        "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
        "verification": {"trusted_commands": [["make"]],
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


class ValidatedType(_Base):
    def test_validate_returns_a_value_only_it_makes(self):
        self.assertIsInstance(self.accepted(valid()), project_config.Validated)
        self.assertNotIsInstance(valid(), project_config.Validated)

    def test_a_validated_config_is_returned_as_it_is(self):
        once = self.accepted(valid())
        self.assertIs(self.accepted(once), once)

    def test_validate_does_not_change_the_caller_s_object(self):
        config = valid()
        before = copy.deepcopy(config)
        self.accepted(config)
        self.assertEqual(config, before)


class Statuses(_Base):
    def test_the_three_lists_are_required(self):
        for name in ("workable", "done", "held"):
            with self.subTest(missing=name):
                config = valid()
                del config["tracker"]["statuses"][name]
                self.assertIn(name, str(self.refused(config)))

    def test_workable_and_done_may_not_be_empty(self):
        for name in ("workable", "done"):
            with self.subTest(empty=name):
                config = valid()
                config["tracker"]["statuses"][name] = []
                self.assertIn(name, str(self.refused(config)))

    def test_held_may_be_empty(self):
        config = valid()
        config["tracker"]["statuses"]["held"] = []
        self.assertEqual(self.accepted(config)["tracker"]["statuses"]["held"], [])

    def test_a_text_in_two_lists_is_refused(self):
        config = valid()
        config["tracker"]["statuses"]["held"] = ["CODING"]
        self.assertIn("already in", str(self.refused(config)))

    def test_the_lists_are_read_exactly(self):
        config = self.accepted(valid())
        self.assertEqual(project_config.statuses(config),
                         (("CODING", "READY"), ("DONE",), ("BLOCKED",)))

    def test_a_status_with_a_newline_is_refused(self):
        config = valid()
        config["tracker"]["statuses"]["done"] = ["DONE\n"]
        self.assertIn("control character", str(self.refused(config)))


class Links(_Base):
    def test_the_adapter_gets_one_link_and_its_direction(self):
        inward = project_config.adapter_link(self.accepted(valid()))
        self.assertEqual(inward, {"name": "is blocked by",
                                  "direction": "inward"})
        config = valid()
        config["tracker"]["blocks_link"] = "blocks"
        outward = project_config.adapter_link(self.accepted(config))
        self.assertEqual(outward, {"name": "blocks", "direction": "outward"})

    def test_a_link_nobody_defined_is_refused(self):
        for link in ("is bloked by", "depends on", "BLOCKS"):
            with self.subTest(link=link):
                config = valid()
                config["tracker"]["blocks_link"] = link
                self.assertIn("blocks_link", str(self.refused(config)))

    def test_the_default_is_the_inward_link(self):
        self.assertEqual(self.accepted(valid())["tracker"]["blocks_link"],
                         "is blocked by")


class KeyShapes(_Base):
    def test_each_kind_s_own_key_shape(self):
        cases = (("fixture", "MY_P-1"), ("jira", "AB_1-1234567890"),
                 ("bitbucket", "12"), ("github", "9"))
        for kind, key in cases:
            with self.subTest(kind=kind):
                config = valid()
                config["tracker"]["kind"] = kind
                config["selection"] = {"keys": [key]}
                self.assertEqual(self.accepted(config)["selection"]["keys"],
                                 [key])

    def test_a_key_of_another_shape_is_refused_and_named_safely(self):
        cases = (("fixture", "a-1"), ("jira", "AB-12345678901"),
                 ("bitbucket", "ABC-1"))
        for kind, key in cases:
            with self.subTest(kind=kind):
                config = valid()
                config["tracker"]["kind"] = kind
                config["selection"] = {"keys": [key]}
                error = self.refused(config)
                self.assertIn("selection.keys", str(error))

    def test_a_key_with_a_control_character_is_not_printed(self):
        config = valid()
        config["selection"] = {"keys": ["A-1\x07"]}
        error = self.refused(config)
        self.assertNotIn("\x07", str(error))

    def test_a_key_named_twice_is_refused(self):
        config = valid()
        config["selection"] = {"keys": ["A-1", "A-1"]}
        self.assertIn("twice", str(self.refused(config)))


class EveryText(_Base):
    """R5: one test sends the same bad text through every text field."""

    FIELDS = ("project_id", "tracker.url", "tracker.project", "code.host",
              "code.repo", "code.default_branch", "selection.epic",
              "plan_home.allowed_authors", "verification.trusted_commands",
              "publish.credential_profile", "settings.release_refs",
              "tracker.statuses.done", "tracker.kind", "tracker.blocks_link",
              "data_policy:fields")

    def set_field(self, config, path, value):
        if path == "data_policy:fields":
            config["data_policy"]["allow"] = [value]
            return config
        if path == "publish.credential_profile":
            config["publish"] = {"credential_profile": value}
            return config
        target = config
        parts = path.split(".")
        for step in parts[:-1]:
            target = target[step]
        if path == "selection.epic":
            config["selection"] = {"epic": value} if value else {"epic": "E-1"}
            return config
        if path in ("plan_home.allowed_authors", "settings.release_refs",
                    "tracker.statuses.done", "verification.trusted_commands"):
            target[parts[-1]] = [[value]] if path == \
                "verification.trusted_commands" else [value]
            if path == "tracker.statuses.done" and not value:
                target[parts[-1]] = ["DONE"]
            if path == "settings.release_refs" and not value:
                target[parts[-1]] = ["refs/heads/main"]
            if path == "plan_home.allowed_authors" and not value:
                target[parts[-1]] = ["owner"]
            return config
        target[parts[-1]] = value
        return config

    def test_a_trailing_newline_is_refused_everywhere(self):
        for path in self.FIELDS:
            with self.subTest(field=path):
                base = "A-1" if path.startswith("selection") else "value"
                body = json.loads(json.dumps(valid()))
                body = self.set_field(body, path, base + "\n")
                with self.assertRaises(ifc.InterfaceRefused):
                    project_config.validate(body)

    def test_a_leading_or_trailing_space_is_refused_where_it_is_not_legal(self):
        for path in ("project_id", "code.host", "settings.release_refs",
                     "tracker.statuses.done"):
            for wrapped in (" value", "value "):
                with self.subTest(field=path, value=wrapped):
                    body = json.loads(json.dumps(valid()))
                    body = self.set_field(body, path, wrapped)
                    with self.assertRaises(ifc.InterfaceRefused):
                        project_config.validate(body)

    def test_a_lone_surrogate_is_refused_everywhere(self):
        for path in self.FIELDS:
            with self.subTest(field=path):
                body = json.loads(json.dumps(valid()))
                body = self.set_field(body, path, "value\ud800")
                with self.assertRaises(ifc.InterfaceRefused):
                    project_config.validate(body)


class Secrets(_Base):
    SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    ARGUMENT = "password=hunter2andmore"

    def all_text_fields(self, body, path="", out=None):
        out = [] if out is None else out
        if isinstance(body, dict):
            for key in body:
                self.all_text_fields(body[key], "%s.%s" % (path, key), out)
        elif isinstance(body, list):
            for position, item in enumerate(body):
                self.all_text_fields(item, "%s[%d]" % (path, position), out)
        elif isinstance(body, str):
            out.append(("%s" % path, body))
        return out

    def test_the_same_secret_is_refused_in_every_text_field(self):
        places = [path for path, _ in self.all_text_fields(valid())]
        self.assertGreater(len(places), 10)
        for path in places:
            with self.subTest(field=path):
                body = json.loads(json.dumps(valid()))
                target = body
                steps = [step for step in path.strip(".").split(".") if step]
                *walk, last = steps
                last = last.split("[")[0]
                for step in walk:
                    target = target[step.split("[")[0]]
                if last.isdigit():
                    continue
                target[last] = self.SECRET
                error = self.refused(body)
                self.assertNotIn(self.SECRET, str(error))
                self.assertNotIn("A1b2C3d4", str(error))

    def test_a_credential_url_in_a_plain_field_is_refused(self):
        # a URL with user info anywhere: only the whole-file sweep sees this one
        config = valid()
        config["code"]["default_branch"] = "https://someone:hunter2@host/x"
        error = self.refused(config)
        self.assertNotIn("hunter2", str(error))
        self.assertNotIn("someone", str(error))

    def test_a_credential_shaped_argument_is_refused(self):
        for value in (self.ARGUMENT, "--password=" + self.ARGUMENT,
                      "https://host/x?token=" + self.ARGUMENT):
            with self.subTest(value=value[:12]):
                body = json.loads(json.dumps(valid()))
                body["code"]["default_branch"] = value
                error = self.refused(body)
                self.assertNotIn("hunter2andmore", str(error))

    def test_user_info_in_a_url_is_refused_and_not_echoed(self):
        config = valid()
        config["tracker"]["url"] = "https://someone:hunter2@tracker.invalid"
        error = self.refused(config)
        self.assertNotIn("hunter2", str(error))
        self.assertNotIn("someone", str(error))


class Schema(_Base):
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

    def test_an_unknown_key_under_every_section_is_refused(self):
        cases = (("trackers", lambda body: body.update(trackers=[])),
                 ("tracker", lambda body: body["tracker"].update(providers={})),
                 ("code", lambda body: body["code"].update(organisation="x")),
                 ("selection", lambda body: body["selection"].update(label="x")),
                 ("verification", lambda body: body["verification"].update(
                     retries=2)),
                 ("plan_home", lambda body: body["plan_home"].update(page="w")),
                 ("publish", lambda body: body.update(
                     publish={"auto_publish_by_default": True})),
                 ("settings", lambda body: body["settings"].update(
                     integration_refs=[])),
                 ("policy", lambda body: body["policy"].update(merge="owner")),
                 ("statuses", lambda body: body["tracker"]["statuses"].update(
                     extra=[])))
        for name, change in cases:
            with self.subTest(section=name):
                config = valid()
                change(config)
                self.assertIn(name, str(self.refused(config)))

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


class Names(_Base):
    def test_an_id_with_spaces_is_refused(self):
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

    def test_an_author_with_a_space_is_refused(self):
        config = valid()
        config["plan_home"]["allowed_authors"] = ["Owner Name "]
        self.assertIn("author name", str(self.refused(config)))

    def test_no_authors_means_nobody(self):
        for home in ({"kind": "comment"}, {"kind": "comment",
                                           "allowed_authors": []}):
            with self.subTest(home=home):
                config = valid()
                config["plan_home"] = dict(home)
                normalised = self.accepted(config)
                self.assertEqual(project_config.plan_authors(normalised), ())


class Selection(_Base):
    def test_two_selections_are_refused(self):
        config = valid()
        config["selection"]["epic"] = "EPIC-1"
        self.assertIn("exactly one", str(self.refused(config)))

    def test_a_selection_that_names_nothing_is_refused(self):
        config = valid()
        config["selection"] = {"keys": []}
        self.assertIn("selection", str(self.refused(config)))

    def test_an_epic_alone_is_accepted(self):
        config = valid()
        config["selection"] = {"epic": "EPIC-1"}
        self.assertEqual(project_config.selection_of(self.accepted(config)),
                         ("epic", "EPIC-1"))


class Commands(_Base):
    def test_one_program_is_a_complete_argv(self):
        for argv in (["make"], ["pytest"], ["./check.sh"],
                     ["python", "-m", "pytest", "-k", "not slow"],
                     ["C:/Program Files/nodejs/npm.cmd", "test"]):
            with self.subTest(argv=argv):
                config = valid()
                config["verification"]["trusted_commands"] = [argv]
                self.assertEqual(self.accepted(config)["verification"]
                                 ["trusted_commands"], [argv])

    def test_a_control_character_in_argv_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [["make", "a\tb"]]
        self.assertIn("control character", str(self.refused(config)))

    def test_an_empty_first_item_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [["", "make"]]
        self.assertIn("trusted_commands", str(self.refused(config)))

    def test_an_empty_argv_is_refused(self):
        config = valid()
        config["verification"]["trusted_commands"] = [[]]
        self.assertIn("argv", str(self.refused(config)))

    def test_no_trusted_command_at_all_is_refused(self):
        config = valid()
        del config["verification"]["trusted_commands"]
        self.assertIn("trusted_commands", str(self.refused(config)))


class Loosen(_Base):
    def test_a_weaker_timeout_is_refused(self):
        config = valid()
        config["verification"]["verify_timeout_s"] = \
            timeout_stack.DEFAULT_VERIFY_TIMEOUT_S - 1
        self.assertIn("verify_timeout_s", str(self.refused(config)))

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

    def test_a_policy_that_weakens_a_floor_is_refused(self):
        for name, value in (("max_dispatches", 99), ("verify_timeout_s", 5),
                            ("stagnation_threshold", 9)):
            with self.subTest(setting=name):
                config = valid()
                del config["verification"][name]
                config["policy"] = {name: value}
                self.assertIn("policy", str(self.refused(config)))

    def test_one_setting_with_two_values_is_refused(self):
        config = valid()
        config["verification"]["max_dispatches"] = 2
        config["policy"] = {"max_dispatches": 1}
        self.assertIn("one setting, one value", str(self.refused(config)))

    def test_a_policy_value_lands_in_verification(self):
        config = valid()
        del config["verification"]["max_dispatches"]
        config["policy"] = {"max_dispatches": 2}
        normalised = self.accepted(config)
        self.assertEqual(normalised["verification"]["max_dispatches"], 2)

    def test_a_stack_that_does_not_nest_is_refused(self):
        config = valid()
        config["verification"]["dispatch_timeout_s"] = 900
        config["verification"]["grace_s"] = timeout_stack.KILL_GRACE_MAX_S + 60
        self.assertIn("grace_s", str(self.refused(config)))


class Policy(_Base):
    def test_an_invalid_data_policy_is_refused(self):
        config = valid()
        config["data_policy"] = {"scan": "secret-engine/v1"}
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("fail_closed", str(error))

    def test_an_unknown_policy_key_is_still_refused(self):
        config = valid()
        config["data_policy"]["publish_everywhere"] = True
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("unknown_key", str(error))

    def test_an_unwired_scan_is_refused(self):
        config = valid()
        config["data_policy"]["scan"] = "secret-engine/v9"
        error = self.refused(config, code=ifc.POLICY_REFUSED)
        self.assertIn("unwired", str(error))

    def test_a_pattern_set_that_is_not_a_name_is_refused(self):
        for value in ([{}], [[]], [3]):
            with self.subTest(value=value):
                config = valid()
                config["data_policy"]["pattern_sets"] = value
                self.refused(config, code=ifc.POLICY_REFUSED)

    def test_a_publish_surface_key_is_validated(self):
        config = valid()
        config["data_policy"]["publish"] = {
            "surfaces": ["plan", "comment"], "targets": ["ticket-comment"]}
        self.assertEqual(project_config.publish_surfaces(self.accepted(config)),
                         frozenset({"plan", "comment"}))

    def test_the_config_and_the_engine_agree(self):
        config = self.accepted(valid())
        self.assertIsInstance(
            scan_engine.validate_policy(dict(config["data_policy"])), dict)


class Publish(_Base):
    def test_auto_publish_is_false_when_absent(self):
        normalised = self.accepted(valid())
        self.assertIs(normalised["publish"]["auto_publish_generated"], False)

    def test_auto_publish_true_without_a_profile_is_refused(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True}
        error = self.refused(config)
        self.assertIn("credential_profile", str(error))

    def test_auto_publish_true_without_a_plan_surface_is_refused(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True,
                             "credential_profile": "edit-profile"}
        config["data_policy"]["publish"] = {"surfaces": ["comment"]}
        self.assertIn("no 'plan' surface", str(self.refused(config)))

    def test_auto_publish_true_with_both_is_accepted(self):
        config = valid()
        config["publish"] = {"auto_publish_generated": True,
                             "credential_profile": "edit-profile"}
        self.assertTrue(self.accepted(config)["publish"]
                        ["auto_publish_generated"])


class Settings(_Base):
    def test_a_full_ref_is_accepted_even_with_a_plus(self):
        for ref in ("refs/heads/release/v1+hotfix", "refs/heads/release/*",
                    "refs/heads/main"):
            with self.subTest(ref=ref):
                config = valid()
                config["settings"]["release_refs"] = [ref]
                self.assertEqual(self.accepted(config)["settings"]
                                 ["release_refs"], [ref])

    def test_a_short_or_malformed_ref_is_refused(self):
        for ref in ("release/*", "refs/tags/*", "refs/tags/main", "refs/heads/a b",
                    "refs/heads/a*b", "refs/heads/x.lock", "refs/heads/a..b"):
            with self.subTest(ref=ref):
                config = valid()
                config["settings"]["release_refs"] = [ref]
                self.assertIn("release_refs", str(self.refused(config)))

    def test_missing_release_refs_is_refused(self):
        config = valid()
        del config["settings"]["release_refs"]
        self.assertIn("release_refs", str(self.refused(config)))

    def test_an_empty_list_states_there_are_none(self):
        config = valid()
        config["settings"]["release_refs"] = []
        self.assertEqual(self.accepted(config)["settings"]["release_refs"], [])


class WrongShape(_Base):
    CASES = (
        ("config is a list", (), []),
        ("project_id is a number", ("project_id",), 3),
        ("tracker is a list", ("tracker",), []),
        ("tracker.kind is a number", ("tracker", "kind"), 3),
        ("verification is a list", ("verification",), []),
        ("trusted_commands is an object", ("verification", "trusted_commands"),
         {"python": ["-m"]}),
        ("trusted_commands holds null", ("verification", "trusted_commands"),
         [None]),
        ("policy is a list", ("policy",), []),
        ("settings is a list", ("settings",), []),
        ("release_refs holds a number", ("settings", "release_refs"), [1]),
        ("data_policy is a list", ("data_policy",), []),
        ("data_policy is text", ("data_policy",), "policy_refused"),
        ("selection.keys holds null", ("selection", "keys"), [None]),
        ("statuses is a list", ("tracker", "statuses"), []),
        ("blocker_wait is text", ("tracker", "blocker_wait"), "many"),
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

    def test_a_deeply_nested_file_refuses_without_a_traceback(self):
        path = self.write("c.json", "[" * 20000 + "]" * 20000)
        with self.assertRaises((gate_base.InputRefused, ifc.InterfaceRefused)):
            project_config.load(path)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pc-"))
        self.addCleanup(_rmtree, self.tmp)

    def run_cli(self, document, name="config.json"):
        path = self.tmp / name
        path.write_text(document if isinstance(document, str)
                        else json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--config", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_a_valid_config_exits_zero(self):
        done = self.run_cli(valid())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])

    def test_a_refused_config_exits_two_with_a_path(self):
        broken = valid()
        del broken["project_id"]
        done = self.run_cli(broken)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.SCHEMA_REFUSED)
        self.assertEqual(report["field"], "project_id")

    def test_the_credentials_test_through_the_cli(self):
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        for field in ("code.default_branch", "tracker.project"):
            with self.subTest(field=field):
                config = valid()
                target = config
                parts = field.split(".")
                for step in parts[:-1]:
                    target = target[step]
                target[parts[-1]] = secret
                done = self.run_cli(config)
                self.assertEqual(done.returncode, 2)
                self.assertNotIn(secret, done.stdout + done.stderr)

    def test_the_cli_twice_gives_the_same_answer(self):
        first = self.run_cli(valid())
        second = self.run_cli(valid())
        self.assertEqual(first.returncode, 0)
        self.assertEqual(first.stdout, second.stdout)


class Shape(unittest.TestCase):
    def schema(self):
        return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))

    def test_the_schema_is_not_believed_about_what_it_requires(self):
        schema = self.schema()
        self.assertEqual(sorted(schema["properties"]),
                         sorted(project_config.TOP_KEYS))
        for name in schema["required"]:
            with self.subTest(required=name):
                config = valid()
                del config[name]
                with self.assertRaises(ifc.InterfaceRefused):
                    project_config.validate(config)

    def test_the_schema_lists_are_the_module_s_lists(self):
        schema = self.schema()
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
        self.assertEqual(
            sorted(schema["properties"]["tracker"]["properties"]["statuses"]
                   ["required"]), sorted(project_config.STATUS_KEYS))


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
