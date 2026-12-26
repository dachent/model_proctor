"""docs/ONBOARDING.md is a rulebook: every command, key, path and exit code in
it is real.

The document is read, not trusted. The commands come out of it and meet the real
command lines; the config keys meet `contracts/project-config.schema.json`; every
path meets the tree; the exit codes it states meet what the commands return. The
example config it prints is validated by the shipped validator, and the claim it
makes about what does not exist (a backup verb) is checked against the module.

Three mutants — a renamed verb, a dropped key, a missing file — each have to be
rejected by the same checks that accept the text, so a document that drifts from
the code turns this file red instead of shipping a false command.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT

DOC_REL = "docs/ONBOARDING.md"
SCHEMA_REL = "contracts/project-config.schema.json"
PACKAGE = REPO_ROOT / "packages" / "arguspilot"
CORE = REPO_ROOT / "core"

#: A token that names a plan row or a step: it has to arrive with its meaning.
PLAN_ID = re.compile(r"\b(?:S\d+[a-z]?|S-[A-Z]+|R\d{3}|[A-Z]{3}-\d)\b")
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
PLACEHOLDER = r"<[a-z-]+>"


def document():
    return (REPO_ROOT / DOC_REL).read_text(encoding="utf-8")


def schema():
    return json.loads((REPO_ROOT / SCHEMA_REL).read_text(encoding="utf-8"))


def top_keys():
    return tuple(sorted(schema()["properties"]))


def leaf_paths(node=None, prefix=""):
    """Every leaf path of the schema, dotted, the way the document writes them."""
    node = schema() if node is None else node
    out = set()
    for name, body in (node.get("properties") or {}).items():
        path = "%s.%s" % (prefix, name) if prefix else name
        if "properties" in body:
            out |= leaf_paths(body, path)
        else:
            out.add(path)
    return out


def fenced(text, language):
    """The bodies of every fenced block of one language, in order."""
    blocks, current, inside = [], [], None
    for line in text.splitlines():
        if line.startswith("```"):
            if inside is None:
                inside = line[3:].strip()
                current = []
                continue
            if inside == language:
                blocks.append("\n".join(current))
            inside = None
            continue
        if inside is not None:
            current.append(line)
    return blocks


def example_config(text):
    blocks = fenced(text, "json")
    if len(blocks) != 1:
        raise AssertionError("the document prints %d json blocks, not one"
                             % len(blocks))
    return json.loads(blocks[0])


def documented_keys(text):
    """Every backticked dotted token whose head is a top-level config key."""
    heads = set(top_keys())
    return {token for token in re.findall(r"`([^`\n]+)`", text)
            if re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*", token)
            and token.split(".")[0] in heads}


def documented_paths(text):
    """Every path of this repository the document names."""
    return {token for token in re.findall(r"`([^`\n]+\.(?:py|json|md))`", text)
            if token.split("/")[0] in ("core", "packages", "scripts", "docs",
                                       "contracts")}


def documented_commands(text):
    """Every complete command line the document prints, as written."""
    return [line.strip() for block in fenced(text, "powershell")
            for line in block.splitlines() if line.strip().startswith("python ")]


def words(line):
    return [word for word in WORD.findall(line) if len(word) > 1]


def _run(argv, expect=None, cwd=None, env_extra=None, timeout=600):
    env = dict(os.environ)
    env.pop("PYTHONPYCACHEPREFIX", None)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    answer = subprocess.run([sys.executable] + [str(one) for one in argv],
                            cwd=str(cwd or REPO_ROOT), capture_output=True,
                            text=True, timeout=timeout, env=env)
    if expect is not None and answer.returncode != expect:
        raise AssertionError("%s exited %d, not %d: %s"
                             % (" ".join(str(one) for one in argv),
                                answer.returncode, expect,
                                (answer.stdout + answer.stderr)[:800]))
    return answer


def _last_json(answer):
    return json.loads(answer.stdout.strip().splitlines()[-1])


HELP_CACHE = {}


def help_text(script, verb=None):
    key = (str(script), verb)
    if key not in HELP_CACHE:
        argv = [REPO_ROOT / script] + ([verb] if verb else []) + ["--help"]
        answer = _run(argv, timeout=300)
        HELP_CACHE[key] = (answer.returncode, answer.stdout + answer.stderr)
    return HELP_CACHE[key]


def _is_a_verb(body, noun):
    """A word inside one of argparse's `{a,b,c}` groups is a verb of the CLI."""
    for group in re.findall(r"\{([^}]*)\}", body):
        if noun in [item.strip() for item in group.split(",")]:
            return True
    return False


# -- the checks, each one over a text so a mutant meets the same ones ---------

def key_problems(text):
    stated, real = documented_keys(text), leaf_paths()
    problems = ["key %s is in the schema and not in the document" % path
                for path in sorted(real - stated)]
    problems += ["key %s is in the document and not in the schema" % path
                 for path in sorted(stated - real)]
    return problems


def path_problems(text):
    problems = []
    paths = documented_paths(text)
    if DOC_REL not in paths:
        problems.append("the document does not name itself: %s" % DOC_REL)
    problems += ["%s is named and is not a file of this tree" % path
                 for path in sorted(paths) if not (REPO_ROOT / path).is_file()]
    return problems


def id_problems(text):
    return ["%s is named on a line that does not say what it means: %r"
            % (found, line.strip())
            for line in text.splitlines() for found in PLAN_ID.findall(line)
            if len(words(line)) < 6]


def command_problems(text):
    """Every printed command names a script, a verb and flags its CLI has."""
    problems = []
    commands = documented_commands(text)
    if len(commands) < 10:
        problems.append("the document prints %d commands, fewer than a "
                        "rulebook needs" % len(commands))
    for line in commands:
        argv = shlex.split(line, posix=True)
        script = argv[1]
        if not (REPO_ROOT / script).is_file():
            problems.append("%r names no file: %s" % (line, script))
            continue
        code, body = help_text(script)
        if code != 0:
            problems.append("%s does not answer --help" % script)
            continue
        rest = argv[2:]
        nouns = [word for word in rest
                 if not word.startswith("-") and not re.fullmatch(PLACEHOLDER,
                                                                  word)]
        search = body
        has_verbs = "{" in body and "}" in body
        if nouns and has_verbs:
            if not _is_a_verb(body, nouns[0]):
                problems.append("%r: %s has no verb %r"
                                % (line, script, nouns[0]))
                continue
            code, deeper = help_text(script, nouns[0])
            if code != 0:
                problems.append("%r: %s refuses %r"
                                % (line, script, nouns[0]))
                continue
            search = deeper
        elif nouns:
            problems.append("%r: %s takes no argument %r"
                            % (line, script, nouns[0]))
            continue
        for flag in [word for word in rest if word.startswith("--")]:
            if flag not in search:
                problems.append("%r: %s does not take %s"
                                % (line, script, flag))
    return problems


class OnboardingDocument(unittest.TestCase):
    """The document as it stands: keys, paths, commands, and what it claims."""

    def test_every_command_is_a_command_of_this_tree(self):
        self.assertEqual(command_problems(document()), [])

    def test_every_config_key_of_the_schema_is_documented(self):
        self.assertEqual(key_problems(document()), [])

    def test_every_path_it_names_exists(self):
        self.assertEqual(path_problems(document()), [])

    def test_no_plan_id_arrives_without_its_meaning(self):
        self.assertEqual(id_problems(document()), [])

    def test_it_carries_no_machine_specific_text(self):
        text = document()
        for forbidden in ("C:\\\\", "Users\\\\", "schtasks",
                          "Register-ScheduledTask", "TODO", "FIXME"):
            self.assertNotIn(forbidden, text,
                             "%r has no place in a public rulebook" % forbidden)

    def test_the_backup_claim_matches_the_module(self):
        """It says a restore has no command; the module has no command line."""
        self.assertIn("There is no command for this on this build", document())
        source = (CORE / "backup.py").read_text(encoding="utf-8")
        self.assertNotIn("__main__", source)
        self.assertNotIn("argparse", source)

    def test_the_places_a_later_step_changes_are_marked(self):
        """One marker per change the lead's next lane makes: small, and findable."""
        text = document()
        markers = re.findall(r"<!--\s*WIRE-B:(.*?)-->", text, re.DOTALL)
        self.assertEqual(len(markers), 4, markers)
        self.assertNotIn("<!--", re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL),
                         "every comment in the document is closed")
        named = [" ".join(one.split()) for one in markers]
        for keyword in ("arguspilot", "clean", "backup", "settle"):
            self.assertTrue(any(keyword in one for one in named),
                            "no marker names %r: %r" % (keyword, named))

    def test_the_example_config_validates(self):
        with tempfile.TemporaryDirectory(prefix="bvh-onboard-") as scratch:
            target = Path(scratch) / "config.json"
            target.write_text(json.dumps(example_config(document())),
                              encoding="utf-8")
            answer = _run([CORE / "project_config.py", "--config", target])
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)


class Mutants(unittest.TestCase):
    """A document that drifts from the code is rejected by the same checks."""

    def test_a_renamed_verb_is_rejected(self):
        text = document().replace("ops.py doctor --state",
                                  "ops.py docter --state")
        self.assertNotEqual(text, document())
        self.assertIn("has no verb", " ".join(command_problems(text)))

    def test_a_dropped_key_is_rejected(self):
        text = document()
        rows = [line for line in text.splitlines() if "`data_policy.allow`" in line]
        self.assertEqual(len(rows), 1)
        dropped = text.replace(rows[0] + "\n", "")
        self.assertIn("data_policy.allow", " ".join(key_problems(dropped)))
        example = example_config(dropped)
        example.pop("policy")
        with tempfile.TemporaryDirectory(prefix="bvh-onboard-") as scratch:
            target = Path(scratch) / "config.json"
            target.write_text(json.dumps(example), encoding="utf-8")
            answer = _run([CORE / "project_config.py", "--config", target])
        self.assertEqual(answer.returncode, 2)
        self.assertIn("policy", answer.stdout)

    def test_a_missing_file_is_rejected(self):
        text = document().replace("core/project_config.py",
                                  "core/project_configs.py")
        self.assertNotEqual(text, document())
        self.assertIn("core/project_configs.py", " ".join(path_problems(text)))


class RunAsWritten(unittest.TestCase):
    """The commands, in order, against a store built by the document itself."""

    @classmethod
    def setUpClass(cls):
        cls._scratch = tempfile.TemporaryDirectory(prefix="bvh-onboard-run-")
        cls.root = Path(cls._scratch.name)
        for name in ("state", "state/spool", "govroot", "custody", "gov"):
            (cls.root / name).mkdir(parents=True, exist_ok=True)
        (cls.root / "config.json").write_text(
            json.dumps(example_config(document())), encoding="utf-8")
        (cls.root / "settings-read.json").write_text(
            json.dumps(cls._settings_read()), encoding="utf-8")
        (cls.root / "ab-policy.json").write_text(
            json.dumps({"enabled": True, "last_runs": {"window": 2}}),
            encoding="utf-8")
        (cls.root / "roots.json").write_text(json.dumps({
            "state": cls._slash(cls.root / "state"),
            "custody": cls._slash(cls.root / "custody"),
            "gov": cls._slash(cls.root / "gov")}), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._scratch.cleanup()

    @staticmethod
    def _slash(path):
        return str(path).replace("\\", "/")

    @staticmethod
    def _settings_read():
        """One recorded read of a project whose mandatory settings are present."""
        ref = "integration/s1"
        common = [{"name": "pr_only", "state": "present", "value": "required"},
                  {"name": "required_checks", "state": "present",
                   "value": "required: 2"},
                  {"name": "no_force_push", "state": "present",
                   "value": "restricted"},
                  {"name": "no_deletion", "state": "present",
                   "value": "restricted"},
                  {"name": "governor_approval", "state": "present",
                   "value": "required: 1"}]
        main = [{"name": "no_direct_push", "state": "present",
                 "value": "restricted"},
                {"name": "owner_only_merge", "state": "present",
                 "value": "owner: acme-owner"}] + common
        return {"schema": "bvh.settings-preflight/v1",
                "project_id": "acme-widgets",
                "refs": {"main": "main", "integration": [ref], "release": []},
                "read": {"main": main, ref: common},
                "tracker": [{"name": "done_statuses", "state": "present",
                             "value": "Done"},
                            {"name": "owner_only:Done", "state": "present",
                             "value": "owner: acme-owner"},
                            {"name": "transition_automations_off",
                             "state": "present", "value": "off"},
                            {"name": "smart_commits_off", "state": "present",
                             "value": "off"}],
                "not_wanted": [], "baseline": {}}

    def _here(self, *argv, expect=None, env_extra=None):
        return _run(argv, expect=expect, cwd=self.root / "state",
                    env_extra=env_extra)

    def _onboarded(self):
        """The store the document builds; every reader below starts from it."""
        if not (self.root / "state" / "init.json").is_file():
            self._here(PACKAGE / "ops.py", "init",
                       "--state", self.root / "state",
                       "--config", self.root / "config.json", expect=0)
        return self.root / "state"

    def test_1_the_config_validates_and_onboards_once(self):
        config = self.root / "config.json"
        state = self.root / "onboard"
        state.mkdir(exist_ok=True)
        self._here(CORE / "project_config.py", "--config", config, expect=0)
        answer = self._here(PACKAGE / "ops.py", "init", "--state", state,
                            "--config", config, expect=0)
        self.assertTrue(_last_json(answer)["initialized"])
        record = json.loads((state / "init.json").read_text(encoding="utf-8"))
        self.assertEqual(len(record["config_sha256"]), 64)
        again = self._here(PACKAGE / "ops.py", "init", "--state", state,
                           "--config", config, expect=1)
        self.assertEqual(_last_json(again)["code"], "already_initialized")

    def test_2_the_doctor_reads_and_its_rows_are_the_answer(self):
        self._onboarded()
        body = _last_json(self._here(PACKAGE / "ops.py", "doctor",
                                     "--state", self.root / "state", expect=0))
        rows = {row["name"]: row for row in body["rows"]}
        self.assertEqual(rows["outcome_unknown"]["value"], 0)
        states = {row["state"] for row in body["rows"]}
        self.assertTrue(states <= {"OK", "STALE", "UNREADABLE", "NOT_RECORDED",
                                   "UNKNOWN"}, states)
        self.assertIn("NOT_RECORDED", states)

    def test_3_the_export_is_bound_to_a_hash(self):
        self._onboarded()
        target = self.root / "export.json"
        body = _last_json(self._here(PACKAGE / "ops.py", "export-evidence",
                                     "--state", self.root / "state",
                                     "--out", target, expect=0))
        self.assertRegex(body["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(target.is_file())

    def test_4_next_refuses_without_an_imported_session(self):
        self._onboarded()
        body = _last_json(self._here(PACKAGE / "ops.py", "next",
                                     "--state", self.root / "state",
                                     "--sid", "S-1", "--tickets", "WIDG-101",
                                     expect=1))
        self.assertEqual(body["code"], "policy_refused")
        self.assertIn("S-1", body["detail"])

    def test_5_pause_and_resume_are_queued_and_not_applied(self):
        self._onboarded()
        for verb in ("pause", "resume"):
            body = _last_json(self._here(PACKAGE / "ops.py", verb,
                                         "--state", self.root / "state",
                                         "--scope", "acme-widgets", expect=0))
            self.assertTrue(body["queued"])
        rows = {row["name"]: row for row in _last_json(
            self._here(PACKAGE / "ops.py", "doctor",
                       "--state", self.root / "state", expect=0))["rows"]}
        self.assertNotEqual(rows["spool_oldest"]["value"], "empty")

    def test_6_reconcile_reports_and_settles_nothing(self):
        self._onboarded()
        body = _last_json(self._here(PACKAGE / "ops.py", "reconcile",
                                     "--state", self.root / "state",
                                     "--tickets", "WIDG-101", expect=0))
        self.assertEqual(body["intents"]["state"], "not_given")

    def test_7_the_settings_preflight_judges_one_read(self):
        self._here(CORE / "settings_preflight.py", "--input",
                   self.root / "settings-read.json", expect=0)
        broken = self._settings_read()
        broken["read"]["main"] = [row for row in broken["read"]["main"]
                                  if row["name"] != "governor_approval"]
        target = self.root / "settings-read-broken.json"
        target.write_text(json.dumps(broken), encoding="utf-8")
        answer = self._here(CORE / "settings_preflight.py", "--input", target,
                            expect=1)
        self.assertIn("governor_approval", answer.stdout)

    def test_8_the_ab_policy_may_tighten_and_not_disable(self):
        self._here(PACKAGE / "ab_spec.py", "--check-policy",
                   self.root / "ab-policy.json", expect=0)
        disabled = self.root / "ab-policy-disabled.json"
        disabled.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        answer = self._here(PACKAGE / "ab_spec.py", "--check-policy", disabled,
                            expect=1)
        self.assertIn("ab_policy_disabled", answer.stdout)

    def _governor(self, name, **body):
        base = {"db": self._slash(self.root / "missing" / "control.db"),
                "spool": self._slash(self.root / "state" / "spool"),
                "state": self._slash(self.root / "state"),
                "custody": self._slash(self.root / "custody"),
                "gov": self._slash(self.root / "gov"),
                "manifest": self._slash(self.root / "gov" / "manifest.json"),
                "authorized": self._slash(self.root / "gov" / "auth.json")}
        base.update(body)
        target = self.root / name
        target.write_text(json.dumps(base), encoding="utf-8")
        return target

    def test_9_a_governor_that_does_not_start_names_why(self):
        self._onboarded()
        cases = [
            ("kimi-code", {}, "not_implemented",
             self._governor("governor-1.json", adapters="kimi-code")),
            ("nope", {}, "adapter_unknown",
             self._governor("governor-2.json", adapters="nope")),
            ("fake", {"PYTHONPYCACHEPREFIX": self._slash(self.root / "pyc")},
             "policy_refused",
             self._governor("governor-3.json", adapters="fake")),
            ("fake", {}, "schema_refused",
             self._governor("governor-4.json", adapters="fake")),
        ]
        for family, extra, code, config in cases:
            body = _last_json(self._here(PACKAGE / "gov" / "tick.py",
                                         "--config", config, "--once",
                                         expect=2, env_extra=extra))
            self.assertEqual(body["state"], "refused", body)
            self.assertEqual(body["code"], code, body)
        # the store is there and the release manifest is not
        stored = self._governor(
            "governor-5.json", adapters="fake",
            db=self._slash(self.root / "state" / "control.db"))
        body = _last_json(self._here(PACKAGE / "gov" / "tick.py",
                                     "--config", stored, "--once", expect=2))
        self.assertEqual(body["code"], "schema_refused")
        self.assertIn("read_manifest", body["detail"])

    def test_10_the_probes_record_every_channel(self):
        self._here(PACKAGE / "gov" / "probes.py",
                   "--roots", self.root / "roots.json",
                   "--out", self.root / "probes.json", "--no-stop", expect=0)
        body = json.loads((self.root / "probes.json").read_text(encoding="utf-8"))
        self.assertTrue(body["channels"])
        for one in body["channels"]:
            self.assertIn(one["outcome"], ("refused", "possible", "unknown"))
            self.assertIsInstance(one["enforced"], bool)

    def test_11_a_lease_page_is_an_exit_code(self):
        self._onboarded()
        answer = self._here(PACKAGE / "run_lease.py", "status",
                            "--db", self.root / "state" / "control.db",
                            expect=0)
        self.assertNotIn("PAGE", answer.stdout)

    def test_12_a_release_outside_the_governors_root_is_refused(self):
        sys.path.insert(0, str(CORE))
        try:
            import paths                                   # noqa: PLC0415
            gov_root = str(paths.get("gov")).replace("\\", "/").lower()
        finally:
            sys.path.remove(str(CORE))
        if self._slash(self.root / "govroot").lower().startswith(gov_root):
            self.skipTest("the scratch root is under the governor's own root, "
                          "so this refusal cannot be shown here")
        body = _last_json(self._here(REPO_ROOT / "scripts" / "install.py",
                                     "--governor-release", "deadbeefdeadbeef",
                                     "--gov-root", self.root / "govroot",
                                     expect=2))
        self.assertEqual(body["state"], "refused")

    def test_13_the_release_lock_probe_answers_in_its_json(self):
        self._onboarded()
        answer = self._here(REPO_ROOT / "scripts" / "lock_release.py", "probe",
                            "--path", self.root / "state" / "control.db",
                            expect=0)
        self.assertIn("outcome", json.loads(answer.stdout))


if __name__ == "__main__":
    unittest.main()
