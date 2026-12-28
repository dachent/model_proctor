"""docs/ONBOARDING.md is the owner's rulebook, and this file is its proof.

The document is read, not trusted. Every command it prints comes out of the text
and meets the real command line — the script, the verb from argparse's own choice
group, and the flags. Every key it names is a key the code reads: the project
config's against the schema and the validator, the governor's against the tick's
own two lists, the planner's against `gov/planner.py`, the seven platform settings
against `core/settings_preflight.py`. Every path is a file of this tree, and every
exit code it states is the one the command returns when run here.

Six mutants — a renamed verb, a renamed project key, a renamed governor key, a
renamed setting, a renamed planner key, a missing file — each have to turn those
same checks red, so a document that drifts from the code fails here rather than
misleads the owner.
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
CONSOLE = PACKAGE / "console.py"

PLAN_ID = re.compile(r"\b(?:S\d+[a-z]?|S-[A-Z]+|R\d{3}|[A-Z]{3}-\d)\b")
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
NL = chr(10)
PLACEHOLDER = r"<[A-Za-z0-9_.:+-]+>"

#: A value the reader supplies, and one value here, so the text can be run.
PLACEHOLDERS = {
    "config-file": "config.json", "state-root": "state",
    "read-file": "settings-read.json", "policy-file": "ab-policy.json",
    "record-file": "probes.json", "doctor-file": "doctor.json",
    "export-file": "export.json", "gov-config": "governor.json",
    "db-file": "state/control.db", "sid": "S-1", "ticket-key": "WIDG-101",
    "lane-scope": "acme-widgets", "gov-root": "govroot",
    "revision": "deadbeefdeadbeef", "backup-file": "state/backups/one.db",
    "lookup-file": "lookup.json", "your-account": "acme-owner",
    "why": "after a drill", "name": "TrackerAdapter",
    "path.py:Class": "packages/arguspilot/tests/fixtures/tracker.py:Tracker",
}

#: Strings and codes the document names, and the module that must still hold them.
NAMED = (
    ("governor-bar", "packages/arguspilot/bar/hosts.py"),
    ("lane_blocked", "core/outbound_gate.py"),
    ("planner_blocked", "packages/arguspilot/gov/planner.py"),
    ("not_settled", "packages/arguspilot/ops.py"),
    ("lookup_required", "packages/arguspilot/ops.py"),
    ("anchor_missing", "packages/arguspilot/ops.py"),
    ("store_missing", "packages/arguspilot/ops.py"),
    ("already_initialized", "packages/arguspilot/ops.py"),
    ("bvh.lookup/1", "packages/arguspilot/ops.py"),
    ("bvh.target/v1", "packages/arguspilot/gov/targets.py"),
    ("skills.pins.json", "core/skill_pins.py"),
    ("PYTHONPYCACHEPREFIX", "packages/arguspilot/gov/tick.py"),
)


def document():
    return (REPO_ROOT / DOC_REL).read_text(encoding="utf-8")


def module_text(relative):
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def schema():
    return json.loads((REPO_ROOT / SCHEMA_REL).read_text(encoding="utf-8"))


def schema_leaf_paths(node=None, prefix=""):
    node = schema() if node is None else node
    out = set()
    for name, body in (node.get("properties") or {}).items():
        path = "%s.%s" % (prefix, name) if prefix else name
        if "properties" in body:
            out |= schema_leaf_paths(body, path)
        else:
            out.add(path)
    return out


def fenced(text, language):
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
    """The document's one example project config, picked by its own schema.

    The rulebook also prints other JSON artifacts (an `adapters` fragment, a
    recorded settings read); only the block that names the project-config schema
    is the example this test validates, and there must be exactly one.
    """
    blocks = fenced(text, "json")
    found, refused = [], []
    for one in blocks:
        try:
            body = json.loads(one)
        except ValueError:
            refused.append(one[:40])
            continue
        if isinstance(body, dict) and \
                body.get("schema") == "bvh.project-config/v1":
            found.append(body)
    if len(found) != 1:
        raise AssertionError(
            "the document prints %d project-config examples, not one (of %d json "
            "blocks; not JSON: %r)"
            % (len(found), len(blocks), refused))
    return found[0]


def table_rows(text, heading):
    """The rows of the first table under one heading: their cells, as written."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == heading:
            break
    else:
        raise AssertionError("the document has no heading %r" % heading)
    rows, started = [], False
    for line in lines[index + 1:]:
        if line.startswith("|"):
            started = True
            rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
        elif started:
            break
    return [row for row in rows if not set("".join(row)) <= set("-: ")]


def tokens(cell):
    """The backticked tokens of one cell, in order."""
    return re.findall(r"`([^`\n]+)`", cell)


def documented_commands(text):
    """Every command line the document prints: in a block, and in a table cell."""
    out = []
    for block in fenced(text, "powershell"):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("python ") or line.startswith("arguspilot "):
                out.append(line.split(" | ")[0].strip())
    for span in re.findall(r"`((?:python|arguspilot) [^`]+)`", text):
        span = span.split(" | ")[0].strip()
        if "<" in span:
            out.append(span)
    return out


def argv_for(line):
    """The process one printed line starts, with the one name expanded."""
    argv = shlex.split(line, posix=True)
    if argv[0] == "arguspilot":
        return [str(CONSOLE), "--as", "arguspilot"] + argv[1:]
    if argv[0] == "python":
        return [argv[1]] + argv[2:]
    return argv


def _run(argv, expect=None, cwd=None, env_extra=None, timeout=600,
         governor=False):
    env = dict(os.environ)
    env.pop("PYTHONPYCACHEPREFIX", None)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    prefix = []
    if governor:
        # a governor is started by its definition (`py_start`): beside a release
        # it is refused any other way (STO-1[4]), and the case below is about
        # the store, not the start
        import py_start
        prefix = py_start.flags(str(argv[0]))
    answer = subprocess.run([sys.executable] + prefix + [str(one) for one in argv],
                            cwd=str(cwd or REPO_ROOT), capture_output=True,
                            text=True, timeout=timeout, env=env)
    if expect is not None and answer.returncode != expect:
        raise AssertionError("%s exited %d, not %d: %s"
                             % (" ".join(str(one) for one in argv),
                                answer.returncode, expect,
                                (answer.stdout + answer.stderr)[:800]))
    return answer


def _git(args, expect=None, cwd=None):
    """One git command, with `git` itself as the program."""
    answer = subprocess.run(["git"] + [str(one) for one in args],
                            cwd=str(cwd or REPO_ROOT), capture_output=True,
                            text=True, timeout=300)
    if expect is not None and answer.returncode != expect:
        raise AssertionError("git %s exited %d, not %d: %s"
                             % (" ".join(str(one) for one in args),
                                answer.returncode, expect,
                                (answer.stdout + answer.stderr)[:600]))
    return answer


def _last_json(answer):
    return json.loads(answer.stdout.strip().splitlines()[-1])


HELP_CACHE = {}


def _help(base, verb=None):
    """The CLI's own help, with a verb where the CLI takes one."""
    key = (tuple(str(one) for one in base), verb)
    if key not in HELP_CACHE:
        argv = [REPO_ROOT / str(base[0])] + list(base[1:]) \
            + ([verb] if verb else []) + ["--help"]
        answer = _run(argv, timeout=300)
        HELP_CACHE[key] = (answer.returncode, answer.stdout + answer.stderr)
    return HELP_CACHE[key]


def _is_a_verb(body, noun):
    for group in re.findall(r"\{([^}]*)\}", body):
        if noun in [item.strip() for item in group.split(",")]:
            return True
    return False


def _split(line):
    """One printed line as (base, rest): the process, and what it is given."""
    argv = shlex.split(line, posix=True)
    if argv[0] == "arguspilot":
        return [CONSOLE, "--as", "arguspilot"], argv[1:]
    if argv[0] == "python":
        base, rest = [argv[1]], argv[2:]
        if str(base[0]).endswith("console.py") and rest[:1] == ["--as"]:
            base = [argv[1], "--as", rest[1]]
            rest = rest[2:]
        return base, rest
    return argv, []


def _console_verbs(name):
    """The verbs one console name offers, from the module that defines them."""
    import importlib.util
    if name == "runproctor":
        spec = importlib.util.spec_from_file_location(
            "_onboarding_console", str(CONSOLE))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return tuple(module.RUNPROCTOR_VERBS)
    spec = importlib.util.spec_from_file_location(
        "_onboarding_ops", str(PACKAGE / "ops.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.VERBS)


# -- the checks, each over a text so a mutant meets the same ones -------------

def command_problems(text):
    """Every printed command names a script, a verb and flags its CLI has."""
    problems, seen = [], documented_commands(text)
    if len(seen) < 15:
        problems.append("the document prints %d commands, fewer than the "
                        "rulebook needs" % len(seen))
    for line in seen:
        base, rest = _split(line)
        script = str(base[0])
        if not (REPO_ROOT / script).is_file():
            problems.append("%r names no file: %s" % (line, script))
            continue
        if script.endswith("console.py"):
            noun = rest[0] if rest else ""
            if noun not in _console_verbs(base[2]):
                problems.append("%r: %s offers no verb %r"
                                % (line, script, noun))
                continue
            code, deeper = _help([PACKAGE / "ops.py"], noun)
            if code != 0:
                problems.append("%r: ops.py refuses %r" % (line, noun))
                continue
            for flag in [one for one in rest[1:] if one.startswith("--")]:
                if flag not in deeper:
                    problems.append("%r: ops.py %s does not take %s"
                                    % (line, noun, flag))
            continue
        code, body = _help(base)
        if code != 0:
            problems.append("%s does not answer --help" % script)
            continue
        nouns, skip = [], False
        for one in rest:
            if skip:
                skip = False
                continue
            if one.startswith("-"):
                skip = one in ("--repo", "--hook", "--config", "--state",
                               "--out", "--path", "--backup", "--lookup",
                               "--sid", "--tickets", "--issue", "--when",
                               "--now", "--interval", "--scope", "--actor",
                               "--reason", "--gov-root", "--release",
                               "--revision", "--db", "--name")
                continue
            if re.fullmatch(PLACEHOLDER, one):
                continue
            nouns.append(one)
        search = body
        if nouns and "{" in body and "}" in body:
            if not _is_a_verb(body, nouns[0]):
                problems.append("%r: %s has no verb %r"
                                % (line, script, nouns[0]))
                continue
            code, deeper = _help(base, nouns[0])
            if code != 0:
                problems.append("%r: %s refuses %r" % (line, script, nouns[0]))
                continue
            search = deeper
        elif nouns:
            problems.append("%r: %s takes no argument %r"
                            % (line, script, nouns[0]))
            continue
        for flag in [one for one in rest if one.startswith("--")]:
            if flag not in search:
                problems.append("%r: %s does not take %s"
                                % (line, script, flag))
    return problems


def project_key_problems(text):
    """The project config's keys: the schema's leaves, and exactly those."""
    stated = {token for row in table_rows(text, "### Every key the owner decides")
              for token in tokens(row[0])}
    # a section's own row (`policy`) stands beside its keys; the leaves are what
    # the schema has, so a token that is another token's prefix is dropped
    stated = {one for one in stated
              if not any(other != one and other.startswith(one + ".")
                         for other in stated)}
    real = schema_leaf_paths()
    problems = ["project key %s is in the schema and not in the document" % path
                for path in sorted(real - stated)]
    problems += ["project key %s is in the document and not in the schema" % path
                 for path in sorted(stated - real)]
    return problems


def governor_key_problems(text):
    """The governor config's keys: the tick's own two lists, and exactly those."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_onboarding_tick", str(PACKAGE / "gov" / "tick.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real = set(module.CONFIG_REQUIRED) | set(module.CONFIG_OPTIONAL)
    stated = {token for row in table_rows(text, "## 2. The governor's own config")
              for token in tokens(row[0])}
    problems = ["governor key %s is in the tick and not in the document" % key
                for key in sorted(real - stated)]
    problems += ["governor key %s is in the document and not in the tick" % key
                 for key in sorted(stated - real)]
    return problems


def planner_key_problems(text):
    """Every planner key the document names is one `gov/planner.py` reads."""
    source = module_text("packages/arguspilot/gov/planner.py")
    stated = {token for row in table_rows(text, "### The planner block")
              for token in tokens(row[0])}
    if not stated:
        return ["the document names no planner key"]
    return ["planner key %s is not read by gov/planner.py" % key
            for key in sorted(stated) if '"%s"' % key not in source]


def setting_problems(text):
    """The seven mandatory settings, and the one read beside them, by name."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_onboarding_preflight", str(CORE / "settings_preflight.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real = set(module.MAIN_SETTINGS) | set(module.REF_SETTINGS)
    stated = {token for row in table_rows(text, "### The seven settings, on both hosts")
              for token in tokens(row[0])}
    problems = ["setting %s is read by the preflight and not in the document" % name
                for name in sorted(real - stated)]
    problems += ["setting %s is in the document and not read by the preflight" % name
                 for name in sorted(stated - real)]
    if "required_approvals" not in text:
        problems.append("the read-beside approving count is not named")
    return problems


def path_problems(text):
    problems = []
    paths = {token for token in re.findall(r"`([^`\n]+\.(?:py|json|md))`", text)
             if token.split("/")[0] in ("core", "packages", "scripts", "docs",
                                        "contracts")}
    if DOC_REL not in paths:
        problems.append("the document does not name itself: %s" % DOC_REL)
    problems += ["%s is named and is not a file of this tree" % path
                 for path in sorted(paths) if not (REPO_ROOT / path).is_file()]
    return problems


def named_problems(text):
    """Every code and string the document quotes is still in its module."""
    problems = []
    for word, module in NAMED:
        if word in text and word not in module_text(module):
            problems.append("%s is quoted and %s does not hold it" % (word, module))
    return problems


def id_problems(text):
    return ["%s is named on a line that does not say what it means: %r"
            % (found, line.strip())
            for line in text.splitlines() for found in PLAN_ID.findall(line)
            if len([word for word in WORD.findall(line) if len(word) > 1]) < 6]


class OnboardingDocument(unittest.TestCase):
    """The document as it stands: commands, keys, settings, paths, claims."""

    def test_every_command_is_a_command_of_this_tree(self):
        self.assertEqual(command_problems(document()), [])

    def test_the_project_keys_are_the_schema_s(self):
        self.assertEqual(project_key_problems(document()), [])

    def test_the_governor_keys_are_the_tick_s(self):
        self.assertEqual(governor_key_problems(document()), [])

    def test_the_planner_keys_are_the_planner_s(self):
        self.assertEqual(planner_key_problems(document()), [])

    def test_the_seven_settings_are_the_preflight_s(self):
        self.assertEqual(setting_problems(document()), [])

    def test_every_path_it_names_exists(self):
        self.assertEqual(path_problems(document()), [])

    def test_every_code_it_quotes_is_still_in_its_module(self):
        self.assertEqual(named_problems(document()), [])

    def test_no_plan_id_arrives_without_its_meaning(self):
        self.assertEqual(id_problems(document()), [])

    def test_every_required_config_key_has_a_line(self):
        """A key `project_config` requires but the guide never names is red.

        The required set is the module's own (`TOP_KEYS` minus the keys it
        accepts as optional); a required *section* whose keys are all optional
        (`selection`, `policy`) is stated by its own row with "yes".
        """
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_guide_project_config", str(CORE / "project_config.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        optional = {"publish", "owner_shell", "agent_tools", "owner_only_steps",
                    "path_classes"}
        required = set(module.TOP_KEYS) - optional
        rows = table_rows(document(), "### Every key the owner decides")
        for key in sorted(required):
            stated = [one for one in rows
                      if one[0] == "`%s`" % key or one[0].startswith("`%s." % key)]
            self.assertTrue(stated, "the guide has no line for %r" % key)
            if [one for one in stated if one[0] == "`%s`" % key]:
                own = [one for one in stated if one[0] == "`%s`" % key][0]
                self.assertEqual(own[1].strip(), "yes",
                                 "%r is required and its own row does not say so"
                                 % key)
            else:
                # a section whose keys are alternatives or floors: no row says
                # "yes", and none says "no" either
                self.assertFalse(all(one[1].strip() == "no" for one in stated),
                                 "%r is required and every line says no" % key)

    #: every sentence that denies something, with the line that proves it on this
    #: head; a new denial without a row here is red
    DENIALS = (
        ("no such branch", "core/settings_preflight.py"),
        ("a relay may not start work", "core/grant_register.py"),
        ("not yet shown", "docs/ONBOARDING.md"),
        ("no shipped command sets", "core/hooks_check.py"),
    )
    DENIAL_WORDS = ("does not carry", "no command", "no such", "not built",
                    "nothing writes", "may not", "not yet shown")

    def test_every_denial_sentence_has_a_row(self):
        """A denial without its reason and its proving line is red."""
        text = document()
        problems = []
        for number, line in enumerate(text.splitlines(), 1):
            if line.startswith("|") or line.startswith("```"):
                continue
            for word in self.DENIAL_WORDS:
                if word not in line:
                    continue
                if not any(phrase in line for phrase, _proof in self.DENIALS):
                    problems.append("line %d denies %r with no row: %r"
                                    % (number, word, line.strip()[:90]))
        self.assertEqual(problems, [])
        for phrase, proof in self.DENIALS:
            if phrase in text:
                self.assertTrue((REPO_ROOT / proof).exists(),
                                "%r is proved by %s, which is not here"
                                % (phrase, proof))

    def test_the_sections_two_commands_work_in_a_fresh_project(self):
        """Section 0 walked: the hook and `bvh.harness`, clean lands, bad refused."""
        shipped = REPO_ROOT / ".githooks" / "pre-push"
        self.assertTrue(shipped.is_file(), "the repository ships the hook")
        text = shipped.read_text(encoding="utf-8")
        self.assertIn("bvh.harness", text)
        self.assertIn("hooks_check.py", text)
        import tempfile
        with tempfile.TemporaryDirectory(prefix="bvh-hook-") as scratch:
            base = Path(scratch)
            bare = base / "bare.git"
            _git(["init", "-q", "--bare", str(bare)], expect=0)
            work = base / "work"
            _git(["init", "-q", str(work)], expect=0)
            for name, value in (("user.email", "probe@example.test"),
                                ("user.name", "probe"),
                                ("core.hooksPath", ".githooks")):
                _git(["-C", work, "config", name, value], expect=0)
            # the two commands section 0 prints, verbatim in effect
            hook = work / ".githooks" / "pre-push"
            hook.parent.mkdir()
            hook.write_bytes(shipped.read_bytes())
            _git(["-C", work, "config", "bvh.harness", str(REPO_ROOT)], expect=0)
            (work / "README.md").write_text("clean" + NL, encoding="utf-8")
            _git(["-C", work, "add", "-A"], expect=0)
            _git(["-C", work, "commit", "-q", "-m", "one"], expect=0)
            _git(["-C", work, "push", "-q", str(bare), "HEAD:refs/heads/main"],
                 expect=0)                     # the clean twin lands
            key = "-----BEGIN RSA " + "PRIVATE" + " KEY-----" + NL
            (work / "bad.txt").write_text(key, encoding="utf-8")
            _git(["-C", work, "add", "-A"], expect=0)
            _git(["-C", work, "commit", "-q", "-m", "bad"], expect=0)
            refused = _git(["-C", work, "push", "-q", str(bare),
                            "HEAD:refs/heads/two"])
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("scan_refused", refused.stderr + refused.stdout)

    def test_it_carries_no_machine_specific_text(self):
        text = document()
        for forbidden in ("C:\\\\", "Users\\\\", "schtasks",
                          "Register-ScheduledTask", "TODO", "FIXME"):
            self.assertNotIn(forbidden, text,
                             "%r has no place in a public rulebook" % forbidden)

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
        text = document().replace("arguspilot doctor --state",
                                  "arguspilot docter --state")
        self.assertNotEqual(text, document())
        self.assertIn("offers no verb", " ".join(command_problems(text)))
        text = document().replace("run_lease.py status --db",
                                  "run_lease.py statuss --db")
        self.assertIn("has no verb", " ".join(command_problems(text)))

    def test_a_renamed_project_key_is_rejected(self):
        text = document().replace("`code.owner`", "`code.owner_account`")
        self.assertIn("code.owner_account", " ".join(project_key_problems(text)))

    def test_a_renamed_governor_key_is_rejected(self):
        text = document().replace("`wal_ceiling_bytes`", "`wal_ceiling`")
        self.assertIn("wal_ceiling", " ".join(governor_key_problems(text)))

    def test_a_renamed_setting_is_rejected(self):
        text = document().replace("`no_force_push`", "`no_force_pushes`")
        self.assertIn("no_force_pushes", " ".join(setting_problems(text)))

    def test_a_renamed_planner_key_is_rejected(self):
        text = document().replace("`timeout_s`", "`timeout_seconds`")
        self.assertIn("timeout_seconds", " ".join(planner_key_problems(text)))

    def test_a_missing_file_is_rejected(self):
        text = document().replace("core/project_config.py",
                                  "core/project_configs.py")
        self.assertIn("core/project_configs.py", " ".join(path_problems(text)))

    def test_a_dropped_required_key_is_rejected(self):
        text = document()
        rows = [line for line in text.splitlines() if "`data_policy.allow`" in line]
        self.assertEqual(len(rows), 1)
        self.assertIn("data_policy.allow",
                      " ".join(project_key_problems(text.replace(rows[0] + "\n", ""))))


class RunAsWritten(unittest.TestCase):
    """The commands, run in order, against a store the document itself builds."""

    @classmethod
    def setUpClass(cls):
        cls._scratch = tempfile.TemporaryDirectory(prefix="bvh-onboard-run-")
        cls.root = Path(cls._scratch.name)
        for name in ("state", "state/spool", "onboard", "govroot", "custody", "gov"):
            (cls.root / name).mkdir(parents=True, exist_ok=True)
        (cls.root / "config.json").write_text(
            json.dumps(example_config(document())), encoding="utf-8")
        (cls.root / "settings-read.json").write_text(
            json.dumps(cls._settings_read()), encoding="utf-8")
        (cls.root / "ab-policy.json").write_text(
            json.dumps({"enabled": True, "last_runs": {"window": 2}}),
            encoding="utf-8")
        (cls.root / "lookup.json").write_text(
            json.dumps({"schema": "bvh.lookup/1", "objects": {}, "comments": {},
                        "tickets": {}}), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._scratch.cleanup()

    @staticmethod
    def _slash(path):
        return str(path).replace("\\", "/")

    @staticmethod
    def _settings_read():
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

    def _here(self, *argv, expect=None, env_extra=None, governor=False):
        return _run(argv, expect=expect, cwd=self.root / "state",
                    env_extra=env_extra, governor=governor)

    def _name(self, *argv, expect=None):
        return self._here(CONSOLE, "--as", "arguspilot", *argv, expect=expect)

    def _onboarded(self):
        if not (self.root / "state" / "init.json").is_file():
            self._name("init", "--state", self.root / "state",
                       "--config", self.root / "config.json", expect=0)
        return self.root / "state"

    def test_1_the_config_validates_and_onboards_once(self):
        state = self.root / "onboard"
        self._here(CORE / "project_config.py", "--config",
                   self.root / "config.json", expect=0)
        answer = self._name("init", "--state", state, "--config",
                            self.root / "config.json", expect=0)
        self.assertTrue(_last_json(answer)["initialized"])
        record = json.loads((state / "init.json").read_text(encoding="utf-8"))
        self.assertEqual(len(record["config_sha256"]), 64)
        again = self._name("init", "--state", state, "--config",
                           self.root / "config.json", expect=1)
        self.assertEqual(_last_json(again)["code"], "already_initialized")

    def test_2_a_key_from_another_project_is_refused(self):
        config = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
        config["selection"] = {"keys": ["OTHER-1"]}
        target = self.root / "config-foreign.json"
        target.write_text(json.dumps(config), encoding="utf-8")
        answer = self._here(CORE / "project_config.py", "--config", target,
                            expect=2)
        self.assertIn("selection.keys", answer.stdout)

    def test_3_the_doctor_counts_its_own_answer(self):
        body = _last_json(self._name("doctor", "--state", self._onboarded(),
                                     expect=1))
        self.assertFalse(body["clean"])
        owed = {row["name"] for row in body["not_recorded"]}
        self.assertTrue({"last_tick", "backup", "anchor"} <= owed,
                        [(row["name"], row["state"], row.get("why"))
                         for row in body["rows"]])
        states = {row["state"] for row in body["rows"]}
        self.assertTrue(states <= {"OK", "STALE", "UNREADABLE", "NOT_RECORDED",
                                   "UNKNOWN"}, states)
        self.assertTrue(body["exempt"])

    def test_4_the_probes_record_every_channel(self):
        state = self._onboarded()
        answer = self._name("probes", "--state", state, "--out",
                            self.root / "probes.json", expect=0)
        self.assertTrue(_last_json(answer)["rows"])
        body = json.loads((self.root / "probes.json").read_text(encoding="utf-8"))
        names = {one["channel"] for one in body["channels"]}
        self.assertTrue({"state", "custody", "gov", "governor_stop"} <= names)
        self.assertTrue({"push", "tracker_transition", "spool_write",
                         "mutating_verb", "session_prompt"} <= names)

    def test_5_backup_then_restore_keeps_the_old_store(self):
        state = self._onboarded()
        taken = _last_json(self._name("backup", "--state", state, expect=0))
        self.assertEqual(taken["backup"]["state"], "taken")
        backup = Path(taken["backup"]["path"])
        if not backup.is_absolute():
            backup = self.root / "state" / backup
        self.assertTrue(backup.is_file())
        refused = self._name("restore", "--state", state, "--backup", backup,
                             expect=1)
        self.assertEqual(_last_json(refused)["code"], "schema_refused")
        restored = _last_json(self._name("restore", "--state", state, "--backup",
                                         backup, "--replace", expect=0))
        self.assertEqual(restored["drill"]["outcome"], "passed")
        kept = list(Path(state).glob("control.db.replaced-*"))
        self.assertTrue(kept, "the store that was there is kept")

    def test_6_accept_restore_needs_a_withheld_post(self):
        body = _last_json(self._name("accept-restore", "--state", self._onboarded(),
                                     "--actor", "acme-owner", "--reason",
                                     "after a drill", expect=1))
        self.assertEqual(body["code"], "anchor_missing")

    def test_7_next_refuses_without_an_imported_session(self):
        body = _last_json(self._name("next", "--state", self._onboarded(),
                                     "--sid", "S-1", "--tickets", "WIDG-101",
                                     expect=1))
        self.assertEqual(body["code"], "policy_refused")
        self.assertIn("S-1", body["detail"])

    def test_8_pause_and_resume_are_queued_and_not_applied(self):
        state = self._onboarded()
        for verb in ("pause", "resume"):
            body = _last_json(self._name(verb, "--state", state, "--scope",
                                         "acme-widgets", expect=0))
            self.assertTrue(body["queued"])
        rows = {row["name"]: row for row in _last_json(self._name(
            "doctor", "--state", state, expect=1))["rows"]}
        self.assertNotEqual(rows["spool_oldest"]["value"], "empty")

    def test_9_reconcile_says_what_it_did_not_settle(self):
        body = _last_json(self._name("reconcile", "--state", self._onboarded(),
                                     "--tickets", "WIDG-101", expect=0))
        self.assertIn("not_settled", body)
        self.assertIn("rows", body["not_settled"])

    def test_10_settle_says_there_is_nothing_to_settle(self):
        body = _last_json(self._name("settle", "--state", self._onboarded(),
                                     "--lookup", self.root / "lookup.json",
                                     expect=0))
        self.assertEqual(body["did"], "nothing to settle")

    def test_11_the_settings_preflight_judges_one_read(self):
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

    def test_12_the_ab_policy_may_tighten_and_not_disable(self):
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

    def test_13_a_governor_that_does_not_start_names_why(self):
        self._onboarded()
        refused = self._governor("governor-1.json", adapters="nope")
        body = _last_json(self._here(PACKAGE / "gov" / "tick.py", "--config",
                                     refused, "--once", expect=2))
        self.assertEqual(body["code"], "adapter_unknown")
        plain = self._governor("governor-2.json", adapters="kimi-code")
        body = _last_json(self._here(PACKAGE / "gov" / "tick.py", "--config",
                                     plain, "--once", expect=2))
        self.assertEqual(body["code"], "argument_missing")
        cache = self._governor("governor-3.json", adapters="fake")
        # writing ON, and pinned on: a caller's own PYTHONDONTWRITEBYTECODE would
        # turn the rule off and the case would pass for the wrong reason. The
        # refusal this case is about is "a prefix in force with writing on", and
        # that is what it asks for -- it comes before the store is ever read.
        body = _last_json(self._here(
            PACKAGE / "gov" / "tick.py", "--config", cache, "--once", expect=2,
            env_extra={"PYTHONPYCACHEPREFIX": self._slash(self.root / "pyc"),
                       "PYTHONDONTWRITEBYTECODE": ""}))
        self.assertEqual(body["code"], "policy_refused")
        empty = self._governor("governor-4.json", adapters="fake")
        body = _last_json(self._here(PACKAGE / "gov" / "tick.py", "--config",
                                     empty, "--once", expect=2, governor=True))
        self.assertEqual(body["code"], "schema_refused")
        self.assertIn("store", body["detail"])

    def test_14_the_digest_decides_which_config_is_the_rule_set(self):
        self._onboarded()
        config = self.root / "config.json"
        config.write_text(config.read_text(encoding="utf-8") + "\n",
                          encoding="utf-8")
        governed = self._governor(
            "governor-5.json",
            adapters={"family": "kimi-code",
                      "project": self._slash(self.root / "config.json")})
        body = _last_json(self._here(PACKAGE / "gov" / "tick.py", "--config",
                                     governed, "--once", expect=2))
        self.assertEqual(body["code"], "schema_refused")
        self.assertIn("not the one accepted", body["detail"])

    def test_15_a_lease_page_is_an_exit_code(self):
        answer = self._here(PACKAGE / "run_lease.py", "status", "--db",
                            self._onboarded() / "control.db", expect=0)
        self.assertNotIn("PAGE", answer.stdout)

    def test_16_a_release_outside_the_governors_root_is_refused(self):
        sys.path.insert(0, str(CORE))
        try:
            import paths                                    # noqa: PLC0415
            gov_root = str(paths.get("gov")).replace("\\", "/").lower()
        finally:
            sys.path.remove(str(CORE))
        if self._slash(self.root / "govroot").lower().startswith(gov_root):
            self.skipTest("the scratch root is under the governor's own root")
        body = _last_json(self._here(REPO_ROOT / "scripts" / "install.py",
                                     "--governor-release", "deadbeefdeadbeef",
                                     "--gov-root", self.root / "govroot",
                                     expect=2))
        self.assertEqual(body["state"], "refused")

    def test_17_the_release_lock_probe_answers_in_its_json(self):
        answer = self._here(REPO_ROOT / "scripts" / "lock_release.py", "probe",
                            "--path", self._onboarded() / "control.db", expect=0)
        self.assertIn("outcome", json.loads(answer.stdout))

    def test_18_the_second_name_is_the_narrow_one(self):
        body = _last_json(self._here(CONSOLE, "--as", "runproctor", "init",
                                     "--state", self._onboarded(), expect=1))
        self.assertEqual(body["code"], "verb_not_offered")
        body = _last_json(self._here(CONSOLE, "--as", "nosuch", "doctor",
                                     "--state", self._onboarded(), expect=1))
        self.assertEqual(body["code"], "name_unknown")
        self._here(CONSOLE, "--as", "runproctor", "status", "--state",
                   self._onboarded(), expect=0)


if __name__ == "__main__":
    unittest.main()
