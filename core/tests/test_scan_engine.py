#!/usr/bin/env python3
"""core/scan_engine.py: one engine for the transcript/env scanner (STO-4) and
`outbound_scan` (STO-6).

Synthetic keys are assembled at run time from split literals, so no provider-shaped
string exists in the tree: the repository's own `gitleaks dir` scan stays clean
while the engine is still shown detecting a real shape. Findings carry the rule,
the path and the position — never the matched text.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "scan_engine.py"

sys.path.insert(0, str(ROOT / "core"))
import fixture_scan as fixtures_module  # noqa: E402

# STO-6[3] R24: "in-repo fixtures carry no tool output". The header list, the
# roots and the scan live in one shipped module, fixture_scan: 227 file(s) read under 7 root(s); no tool output, which CI
# and the pre-push gate list run as a command; these nodes import it, so a cut of
# the list fails a shipped check and not only a test. This floor is the hand list
# the check began with — a floor, never the source of the roots.
FIXTURE_ROOTS = (
    ROOT / "evals" / "fixtures",
    ROOT / "harnesses" / "kimi-code" / "wirewatch" / "tests" / "fixtures",
    ROOT / "packages" / "arguspilot" / "replay_corpus" / "fixtures",
    ROOT / "packages" / "arguspilot" / "tests" / "fixtures",
    ROOT / "docs" / "steps",
)
TOOL_OUTPUT_HEADERS = fixtures_module.HEADERS


def fixture_scan(roots):
    return fixtures_module.scan(roots)


def load_engine():
    spec = importlib.util.spec_from_file_location("_scan_engine_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def synthetic(kind="openai"):
    """A provider-shaped key, assembled from parts so it is in no file."""
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    if kind == "openai":
        return "".join(["s", "k", "-", "live", "-"]) + tail
    if kind == "aws":
        return "".join(["AK", "IA"]) + uuid.uuid4().hex[:16].upper()
    if kind == "github":
        return "".join(["gh", "p", "_"]) + uuid.uuid4().hex + uuid.uuid4().hex
    if kind == "slack":
        return "".join(["xox", "b", "-"]) + uuid.uuid4().hex
    if kind == "google":
        return "".join(["AI", "za"]) + uuid.uuid4().hex + uuid.uuid4().hex[:3]
    if kind == "private":
        return "".join(["-----BEGIN ", "RSA PRIVATE KEY", "-----"])
    raise AssertionError(kind)


class DetectionTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_engine()

    def assert_hit(self, text, rule):
        result = self.mod.scan_text(text)
        rules = result.rules
        self.assertIn(rule, rules, f"{rule} not in {rules}")
        return result

    def test_openai_style_key(self):
        key = synthetic("openai")
        result = self.assert_hit(f"provider says {key} today", "openai-style-key")
        finding = result.findings[0]
        self.assertEqual(finding.line, 1)
        self.assertGreater(finding.column, 0)
        self.assertEqual(finding.length, len(key))

    def test_the_published_example_pair_is_free_and_a_look_alike_is_not(self):
        """59: AWS's documented pair is free as whole tokens, by name only."""
        key = "AKIA" + "IOSFODNN7" + "EXAMPLE"
        partner = "wJalr" + "XUtnFEMI" + "/K7MDENG" + "/bPxRfiCY" + "EXAMPLE" + "KEY"
        self.assertEqual(self.mod.scan_text(key).rules, [])
        self.assertEqual(self.mod.scan_text("creds " + partner).rules, [])
        self.assertIn("aws-access-key-id", self.mod.scan_text(
            "AKIA" + "IOSFODNN7" + "EXAMPLX").rules)
        # a marker inside the random part is still a hit (58)
        self.assertIn("github-token", self.mod.scan_text(
            "ghp_" + "a" * 16 + "DUMMY" + "a" * 16).rules)

    def test_an_escaped_json_assignment_is_seen(self):
        """55 (8b): a `"api_key": "<value>"` inside a JSON string, escaped."""
        key = "%032x" % 0x0123456789abcdef0123456789abcdef
        for text in ('{"api_key": "%s"}' % key,
                     'payload = "{\\"api_key\\": \\"%s\\"}"' % key):
            self.assertIn("provider-key-assignment",
                          self.mod.scan_text(text).rules, text)
        aws = "A" * 40
        self.assertIn("aws-secret-access-key", self.mod.scan_text(
            '"{\\"aws_secret_access_key\\": \\"%s\\"}"' % aws).rules)

    def test_aws_access_key_id(self):
        self.assert_hit(f"creds: {synthetic('aws')}", "aws-access-key-id")

    def test_github_token(self):
        self.assert_hit(f"token {synthetic('github')}", "github-token")

    def test_slack_token(self):
        self.assert_hit(f"hook {synthetic('slack')}", "slack-token")

    def test_google_api_key(self):
        self.assert_hit(f"map key {synthetic('google')}", "google-api-key")

    def test_private_key_block(self):
        self.assert_hit(synthetic("private"), "private-key-block")

    def test_bearer_token(self):
        self.assert_hit("Authorization: Bearer " + uuid.uuid4().hex * 2,
                        "bearer-token")

    def test_assignment_shape(self):
        self.assert_hit('api_key = "' + uuid.uuid4().hex + uuid.uuid4().hex[:8] + '"',
                        "provider-key-assignment")

    def test_a_finding_never_carries_the_matched_text(self):
        key = synthetic("openai")
        result = self.mod.scan_text(f"here: {key}")
        self.assertTrue(result.findings)
        blob = json.dumps(result.to_dict()) + repr(result.findings)
        self.assertNotIn(key, blob)
        self.assertNotIn(key[4:], blob)

    def test_multiline_positions(self):
        key = synthetic("github")
        result = self.mod.scan_text("clean line\n\nkey " + key + "\n")
        self.assertEqual(result.findings[0].line, 3)


class AllowlistTest(unittest.TestCase):
    """Known false patterns open nothing (5.1 Neon R24 row)."""

    def setUp(self):
        self.mod = load_engine()

    def test_a_ticket_key_is_not_a_hit(self):
        result = self.mod.scan_text("refs OPS-1234 and ABC-7, plus PROJ-2026-12")
        self.assertEqual(result.findings, [])

    def test_a_sha256_digest_is_not_a_hit(self):
        digest = "".join([uuid.uuid4().hex, uuid.uuid4().hex])
        self.assertEqual(len(digest), 64)
        self.assertEqual(self.mod.scan_text(f"sha256 {digest}").findings, [])

    def test_a_uuid_is_not_a_hit(self):
        self.assertEqual(self.mod.scan_text(str(uuid.uuid4())).findings, [])

    def test_only_a_whole_token_marker_frees_a_value(self):
        # 20a: the rule changed on purpose — a marker frees a value only when
        # the WHOLE value is a known fixture, never as a substring.
        self.assertEqual(self.mod.scan_text("api_key = \"REDACTED\"").findings, [])
        self.assertEqual(self.mod.scan_text("api_key = example").findings, [])
        self.assertTrue(self.mod.scan_text(
            "api_key = REDACTED" + uuid.uuid4().hex).findings)
        self.assertTrue(self.mod.scan_text(
            "api_key = " + "EXAMPLEKEYQWERTY" + "123456").findings)

    def test_a_digest_inside_a_provider_key_is_still_a_hit(self):
        """The allowlist covers a whole token, not a part of one."""
        key = synthetic("openai")
        self.assertTrue(self.mod.scan_text(key).findings)

    def test_a_project_allow_pattern_is_honoured(self):
        key = synthetic("openai")
        pattern = "".join(["s", "k", "-[A-Za-z0-9-]{20,}"])
        self.assertTrue(self.mod.scan_text(f"x {key}").findings)
        self.assertEqual(self.mod.scan_text(f"x {key}", allow=[pattern]).findings, [])

    def test_the_builtin_allowlist_is_reviewed_in_repo(self):
        """The allow rules are named, not a blanket 'ignore everything'."""
        names = [name for name, _pattern in self.mod.ALLOW_RULES]
        self.assertIn("issue-key", names)
        self.assertIn("hex-digest", names)
        self.assertIn("uuid", names)


class FileScanTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_engine()
        self.tmp = Path(tempfile.mkdtemp(prefix="scan-engine-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_utf16_file_is_read_by_its_byte_order_mark(self):
        """Red: PowerShell's old default decoded as UTF-8 matched nothing."""
        key = synthetic("openai")
        for name, bom, codec in (("le.txt", b"\xff\xfe", "utf-16-le"),
                                 ("be.txt", b"\xfe\xff", "utf-16-be")):
            target = self.tmp / name
            target.write_bytes(bom + ("provider %s now\n" % key).encode(codec))
            result = self.mod.scan_file(target)
            self.assertIn("openai-style-key", result.rules, (name, result))
        # the bytes path answers the same, and plain UTF-8 is unchanged
        self.assertIn("openai-style-key",
                      self.mod.scan_text((b"\xff\xfe" + (
                          "provider %s now\n" % key).encode("utf-16-le"))).rules)
        self.assertIn("openai-style-key",
                      self.mod.scan_text(("provider %s" % key).encode("utf-8")).rules)
        self.assertTrue(self.mod.scan_text(
            "an ordinary line".encode("utf-8")).clean)

    def test_a_file_on_disk_is_scanned_with_its_path(self):
        target = self.tmp / "wire.jsonl"
        target.write_text('{"role":"user","text":"key ' + synthetic("openai")
                          + '"}\n', encoding="utf-8")
        result = self.mod.scan_file(target)
        self.assertEqual(result.read, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.findings[0].path, str(target))

    def test_a_json_escaped_key_is_still_found(self):
        key = synthetic("github")
        target = self.tmp / "wire.jsonl"
        target.write_text(json.dumps({"text": "x " + key}) + "\n", encoding="utf-8")
        self.assertTrue(self.mod.scan_file(target).findings)

    def test_a_tree_counts_found_read_and_failed(self):
        (self.tmp / "a.txt").write_text("clean\n", encoding="utf-8")
        (self.tmp / "b.txt").write_text(synthetic("openai") + "\n", encoding="utf-8")
        (self.tmp / "sub").mkdir()
        (self.tmp / "sub" / "c.txt").write_text("clean\n", encoding="utf-8")
        result = self.mod.scan_tree(self.tmp)
        self.assertEqual(result.found, 3)
        self.assertEqual(result.read, 3)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.hits, 1)

    def test_one_unreadable_file_fails_the_scan_with_counts(self):
        """CTL-2 shape: read less than found is a failure, not a clean scan."""
        (self.tmp / "a.txt").write_text("clean\n", encoding="utf-8")
        (self.tmp / "b.txt").write_text("clean\n", encoding="utf-8")
        real_read = self.mod._open_blocks

        def fake_read(path, *args, **kwargs):
            if Path(path).name == "b.txt":
                raise OSError("access denied (fixture)")
            return real_read(path, *args, **kwargs)

        with mock.patch.object(self.mod, "_open_blocks", fake_read):
            result = self.mod.scan_tree(self.tmp)
        self.assertEqual(result.found, 2)
        self.assertEqual(result.read, 1)
        self.assertEqual(result.failed, 1)
        self.assertIn("access denied", result.failures[0])

    def test_a_missing_file_is_a_failure_not_a_clean_scan(self):
        result = self.mod.scan_file(self.tmp / "absent.txt")
        self.assertEqual(result.read, 0)
        self.assertEqual(result.failed, 1)
        self.assertTrue(result.failures)


class EnvScanTest(unittest.TestCase):
    """The env scanner names the variable and the rule, never the value."""

    def setUp(self):
        self.mod = load_engine()

    def test_a_value_key_names_the_variable_not_the_value(self):
        key = synthetic("openai")
        hits = self.mod.scan_env({"PATH": "C:\\Windows", "PROVIDER_KEY": key})
        self.assertEqual([h["name"] for h in hits], ["PROVIDER_KEY"])
        self.assertIn("openai-style-key", hits[0]["rule"])
        self.assertNotIn(key, json.dumps(hits))

    def test_a_clean_env_has_no_hits(self):
        self.assertEqual(self.mod.scan_env({"PATH": "C:\\Windows"}), [])


class FixtureOutputTest(unittest.TestCase):
    """STO-6[3]: in-repo fixtures carry no tool output.

    A fixture is hand-written evidence: a tool's raw output pasted into one
    hands the outbound gate text nobody reviewed on every tick (an endless
    refusal). The rule is the closed header list above.

    The trees are **discovered from git**, never listed: every tracked file that
    is not Python source and lies in a `fixtures` / `behaviour` / `corpus` tree,
    under a `tests` or `evals` tree, or under `docs/steps` (the step records that
    embed their cases) is a fixture body. A new fixture folder anywhere is read
    without anyone adding it here — finding 30 was exactly a hand list that had
    forgotten `harnesses/kimi-code/replay/behaviour/`.

    One exception, by the tree's own declaration: an S-FX behaviour row
    (`"class": "harness_session_behaviour"`) enumerates *shape names* — its
    `"type": "tool_result"` field names an event kind and carries a provenance
    hash, no text (its README and its verifier say so). The record-shaped
    headers do not fire on such a row; a pasted block (`<function_results>` and
    the rest) still does, in the row, in the README and anywhere else.
    """

    CORPUS_CLASS = fixtures_module.CORPUS_CLASS
    SHAPE_HEADERS = fixtures_module.SHAPE_HEADERS

    @staticmethod
    def tracked_paths():
        """Every tracked path, from git; no walk of the machine."""
        import subprocess
        done = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise AssertionError("git ls-files refused: %s"
                                 % done.stderr.strip()[:300])
        return [one for one in done.stdout.split(chr(0)) if one]

    @classmethod
    def fixture_roots(cls):
        """The maximal directories that hold a tracked fixture body."""
        return fixtures_module.roots(ROOT)

    @staticmethod
    def covers(roots, folder):
        """Is  inside a root, or a root inside it (a tree above it)?"""
        folder = Path(folder)
        return any(folder == Path(one) or folder.is_relative_to(Path(one))
                   or Path(one).is_relative_to(folder) for one in roots)

    @staticmethod
    def is_corpus_row(path):
        return fixtures_module.is_corpus_row(path)

    def test_no_fixture_carries_a_tool_output_block(self):
        roots = self.fixture_roots()
        self.assertGreater(len(roots), 5, roots)
        # the hand list this check used to walk is a floor, never the source
        for old in FIXTURE_ROOTS:
            self.assertTrue(self.covers(roots, old),
                            "a listed root is no longer read: %s" % old)
        hits, seen = fixture_scan(roots)
        self.assertGreater(seen, 20, "the walk read almost nothing: %d" % seen)
        kept = [(path, name) for path, name in hits
                if not path.endswith(".py")
                and not (name in self.SHAPE_HEADERS and self.is_corpus_row(path))]
        self.assertEqual(kept, [], "a fixture carries a pasted tool transcript")

    def test_the_discovery_reads_the_s_fx_behaviour_tree(self):
        """Finding 30: the tree the hand list forgot is a fixture root now."""
        roots = self.fixture_roots()
        behaviour = ROOT / "harnesses" / "kimi-code" / "replay" / "behaviour"
        self.assertTrue(self.covers(roots, behaviour), roots)
        self.assertTrue(self.covers(roots, ROOT / "evals" / "fixtures"), roots)

    def test_a_planted_tool_output_block_is_named(self):
        """The rule is not vacuous: one planted block is found by its header."""
        tmp = Path(tempfile.mkdtemp(prefix="fixture-output-"))
        try:
            (tmp / "case.md").write_text(
                "one case, hand-written, no tool text\n", encoding="utf-8")
            (tmp / "pasted.md").write_text(
                "a case\n<function_results>\n{\"ok\": true}\n"
                "</function_results>\n", encoding="utf-8")
            (tmp / "binary.bin").write_bytes(b"\x00\x01<function_calls>")
            hits, seen = fixture_scan([tmp])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(seen, 2, "the binary file is not a fixture body")
        self.assertEqual([(Path(path).name, name) for path, name in hits],
                         [("pasted.md", "function-results")])

    def test_the_shipped_check_refuses_a_planted_fixture(self):
        # S3-O56: the list and the scan are a shipped check, not a test helper.
        # CI and the pre-push gate list run `core/fixture_scan.py`; here the
        # command is run over a fixture tree with one planted transcript, and
        # its own answer (`fixture_tool_output`, exit 1) is what a cut of the
        # header list would turn into a pass. Kept as comments: the seed
        # runner reads the verbose verdict on the test's own line.
        tmp = Path(tempfile.mkdtemp(prefix="fixture-shipped-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "case.md").write_text("one case, hand-written\n", encoding="utf-8")
        (tmp / "pasted.md").write_text(
            "a case\n<function_results>\n{\"ok\": true}\n</function_results>\n",
            encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / "core" / "fixture_scan.py"),
             "--folder", str(tmp), "--json"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "fixture_tool_output", answer)
        self.assertEqual([(Path(one["path"]).name, one["header"])
                          for one in answer["hits"]],
                         [("pasted.md", "function-results")], answer)
        (tmp / "pasted.md").unlink()
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / "core" / "fixture_scan.py"),
             "--folder", str(tmp), "--json"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])

    def test_a_walk_that_read_no_file_is_refused(self):
        # STO-6 R24 (S3-O56 r24): a check that saw no file proves nothing. An
        # empty tree, a wrong folder or a repository whose index names no
        # fixture body is refused by the command itself, not reported clean.
        here = str(ROOT / "core" / "fixture_scan.py")
        folder = Path(tempfile.mkdtemp(prefix="fixture-empty-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        empty = subprocess.run(
            [sys.executable, "-B", here, "--folder", str(folder), "--json"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(empty.returncode, 2, empty.stdout + empty.stderr)
        answer = json.loads(empty.stdout)
        self.assertEqual(answer["code"], "fixture_scan_nothing_read", answer)
        self.assertEqual(answer["seen"], 0, answer)
        repo = Path(tempfile.mkdtemp(prefix="fixture-repo-"))
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        git = subprocess.run(["git", "init", "-q", str(repo)],
                             capture_output=True, text=True, timeout=180)
        self.assertEqual(git.returncode, 0, git.stderr)
        bare = subprocess.run(
            [sys.executable, "-B", here, "--repo", str(repo), "--json"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(bare.returncode, 2, bare.stdout + bare.stderr)
        answer = json.loads(bare.stdout)
        self.assertEqual(answer["code"], "fixture_scan_nothing_read", answer)
        self.assertEqual(answer["seen"], 0, answer)

    def test_every_header_matches_its_own_shape(self):
        """A header list emptied to go green, or one that sweeps in this
        repository's own `tool.result` events, is refused."""
        samples = {
            "function-calls": "<function_calls>",
            "function-results": "<function_results>",
            "tool-use-block": "<tool_use>",
            "tool-result-block": "<tool_result>",
            "tool-output-block": "<tool_output>",
            "chat-tool-role": '{"role": "tool", "content": "x"}',
            "tool-use-record": '{"type": "tool_use", "id": "t1"}',
            "tool-result-record": '{"type": "tool_result", "id": "t1"}',
            "tool-output-line": "Tool output: nothing",
        }
        self.assertEqual(sorted(samples),
                         sorted(name for name, _pattern in TOOL_OUTPUT_HEADERS))
        for name, pattern in TOOL_OUTPUT_HEADERS:
            self.assertTrue(re.search(pattern, samples[name]), name)
        own = '{"type": "tool.result", "output": "FAILED one test"}'
        self.assertEqual([name for name, pattern in TOOL_OUTPUT_HEADERS
                          if re.search(pattern, own)], [],
                         "the harness's own event shape is not a tool transcript")


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_engine()

    def valid(self, **over):
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        policy.update(over)
        return policy

    def test_a_valid_policy_is_accepted(self):
        self.assertEqual(self.mod.validate_policy(self.valid())["scan"],
                         "secret-engine/v1")

    def test_an_unwired_scan_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self.valid(scan="allow"))
        self.assertIn("unwired_scan", str(ctx.exception))

    def test_a_missing_scan_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy({"fail_closed": True})
        self.assertIn("scan_missing", str(ctx.exception))

    def test_a_missing_fail_closed_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy({"scan": "secret-engine/v1"})
        self.assertIn("fail_closed_missing", str(ctx.exception))

    def test_fail_closed_must_be_a_boolean(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self.valid(fail_closed="yes"))
        self.assertIn("fail_closed_not_boolean", str(ctx.exception))

    def test_an_unknown_key_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self.valid(fail_open=True))
        self.assertIn("unknown_key", str(ctx.exception))

    def test_a_bad_allow_pattern_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self.valid(allow=["(unclosed"]))
        self.assertIn("bad_allow", str(ctx.exception))

    def test_a_policy_that_is_not_an_object_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused):
            self.mod.validate_policy("fail_closed")


class EngineScannerTest(unittest.TestCase):
    """The scanner object `outbound_scan` hands the body to."""

    def setUp(self):
        self.mod = load_engine()

    def test_clean_body_is_allowed(self):
        engine = self.mod.Engine({"scan": "secret-engine/v1", "fail_closed": True})
        verdict = engine.scan("write", "comment", body="all good")
        self.assertIs(verdict.allowed, True)

    def test_a_hit_under_fail_closed_is_refused_with_rule_names_only(self):
        key = synthetic("openai")
        engine = self.mod.Engine({"scan": "secret-engine/v1", "fail_closed": True})
        verdict = engine.scan("write", "comment", body=f"token {key}")
        self.assertIs(verdict.allowed, False)
        self.assertIn("secret_hit", verdict.reason)
        self.assertIn("openai-style-key", verdict.reason)
        self.assertNotIn(key, verdict.reason)

    def test_a_hit_under_a_permitting_policy_passes_and_is_recorded(self):
        key = synthetic("openai")
        engine = self.mod.Engine({"scan": "secret-engine/v1", "fail_closed": False})
        verdict = engine.scan("write", "comment", body=f"token {key}")
        self.assertIs(verdict.allowed, True)
        self.assertIn("permits", verdict.reason)
        self.assertIn("1 hit", verdict.reason)

    def test_a_structured_body_is_scanned_as_json(self):
        key = synthetic("openai")
        engine = self.mod.Engine({"scan": "secret-engine/v1", "fail_closed": True})
        verdict = engine.scan("write", "comment", body={"text": key})
        self.assertIs(verdict.allowed, False)


class LargeFileTest(unittest.TestCase):
    """Round-3 blocker: a file over the old 8 MiB cap was read truncated and
    reported clean. The whole file is scanned now, in line-aligned blocks."""

    def setUp(self):
        self.mod = load_engine()
        self.tmp = Path(tempfile.mkdtemp(prefix="scan-large-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, payload, filler_bytes=9 * 1024 * 1024):
        path = self.tmp / name
        filler = ("x" * 127 + "\n").encode() * (filler_bytes // 128)
        with open(path, "wb") as handle:
            handle.write(filler)
            handle.write(payload.encode("utf-8"))
        return path

    def test_a_key_past_eight_mebibytes_is_found(self):
        key = synthetic("openai")
        path = self._write("big.log", "key " + key + "\n")
        self.assertGreater(path.stat().st_size, 8 * 1024 * 1024)
        result = self.mod.scan_file(path)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.hits, 1)
        self.assertIn("openai-style-key", result.rules)
        self.assertGreater(result.findings[0].line, 60_000)

    def test_a_key_in_one_line_longer_than_a_block_is_found(self):
        key = synthetic("github")
        path = self.tmp / "long-line.log"
        with open(path, "wb") as handle:
            handle.write(b"a" * (5 * 1024 * 1024))
            handle.write((" " + key + "\n").encode())
        result = self.mod.scan_file(path)
        self.assertEqual(result.hits, 1, result)
        self.assertEqual(result.findings[0].line, 1)

    def test_a_key_at_the_very_end_of_a_large_file_is_found(self):
        key = synthetic("aws")
        path = self._write("tail.log", key)
        self.assertEqual(self.mod.scan_file(path).hits, 1)


class PolicyBoundsTest(unittest.TestCase):
    """A one-character or empty-matching allow pattern would drop everything."""

    def setUp(self):
        self.mod = load_engine()

    def _policy(self, **over):
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        policy.update(over)
        return policy

    def test_an_empty_allow_pattern_is_refused(self):
        for entry in ("", " "):
            with self.subTest(entry=entry):
                with self.assertRaises(self.mod.PolicyRefused) as ctx:
                    self.mod.validate_policy(self._policy(allow=[entry]))
                self.assertIn("bad_allow", str(ctx.exception))

    def test_a_one_character_allow_pattern_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self._policy(allow=["s"]))
        self.assertIn("bad_allow_too_short", str(ctx.exception))

    def test_a_pattern_that_matches_the_empty_string_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self._policy(allow=["x*"]))
        self.assertIn("bad_allow_matches_empty", str(ctx.exception))

    def test_a_one_character_marker_is_refused(self):
        with self.assertRaises(self.mod.PolicyRefused) as ctx:
            self.mod.validate_policy(self._policy(allow_markers=["e"]))
        self.assertIn("bad_allow_markers", str(ctx.exception))


class BytecodeTest(unittest.TestCase):
    """54: a compiled module carries no text its own rules refuse.

    The compiler folds `"a" + "b"` into one constant, so a rule assembled that
    way is in the bytecode whole — and a committed `.pyc` is a push's content.
    The comparison is against the source file's own hits: a module that hits
    nothing in its source must hit nothing compiled.
    """

    def test_no_compiled_module_carries_a_refused_text(self):
        import marshal
        mod = load_engine()
        roots = [ROOT / "core", ROOT / "packages", ROOT / "scripts"]
        bad = []
        checked = 0
        for root in roots:
            for path in sorted(root.rglob("*.py")):
                if "tests" in path.parts or path.name.startswith("test_"):
                    continue
                source = path.read_bytes()
                from_source = set(mod.scan_text(
                    source.decode("utf-8", "replace")).rules)
                blob = marshal.dumps(compile(source, str(path), "exec"))
                from_blob = set(mod.scan_text(
                    blob.decode("latin-1")).rules)
                checked += 1
                extra = sorted(from_blob - from_source)
                if extra:
                    bad.append((str(path).replace("\\", "/"), extra))
        self.assertGreater(checked, 40, "the walk found almost nothing")
        self.assertEqual(bad, [], "a compiled module names a refused shape")


class EveryRuleTest(unittest.TestCase):
    """61: each shaped rule in bare, NAME_-prefixed, JSON, quoted and export form."""

    def setUp(self):
        self.mod = load_engine()
        self.hex = "%032x" % 0x0123456789abcdef0123456789abcdef
        self.cases = {
            "aws-access-key-id": "AKIA" + "A" * 16,
            "github-token": "ghp_" + "a" * 36,
            "openai-style-key": "sk-" + "a" * 36,
            "slack-token": "xoxb-" + "1" * 12,
            "google-api-key": "AIza" + "a" * 35,
            "bearer-token": "Bearer " + "a" * 30,
            "provider-key-assignment": "api_key = " + self.hex,
            "aws-secret-access-key": "aws_secret_access_key = " + "A" * 40,
        }

    def test_every_rule_in_every_form(self):
        for rule, token in self.cases.items():
            forms = {"bare": token,
                     "NAME_": "PROD_" + token,
                     "json": '{"k": "%s"}' % token,
                     "quotes": '"%s"' % token,
                     "export": "export K=" + token}
            for label, text in forms.items():
                self.assertIn(rule, self.mod.scan_text(text).rules,
                              "%s %s: %r" % (rule, label, text))

    def test_a_prefixed_environment_name_is_a_hit(self):
        """61: `FIREWORKS_API_KEY=` — `\\b` failed after the underscore."""
        for name in ("FIREWORKS_API_KEY", "AZURE_CLIENT_SECRET",
                     "OAUTH_ACCESS_TOKEN"):
            self.assertIn("provider-key-assignment", self.mod.scan_text(
                "%s=%s" % (name, self.hex)).rules, name)
            self.assertIn("provider-key-assignment", self.mod.scan_text(
                '{"%s": "%s"}' % (name, self.hex)).rules, name)

    def test_basic_auth_decides_on_the_decoded_form(self):
        import base64
        good = base64.b64encode(("admin:" + self.hex).encode()).decode()
        self.assertIn("basic-auth", self.mod.scan_text(
            "Authorization: Basic " + good).rules)
        for form in ('{"Authorization": "Basic %s"}',
                     "Host: x\r\nAuthorization: Basic %s\r\nAccept: */*",
                     "curl -H 'Authorization: Basic %s' https://x"):
            self.assertIn("basic-auth", self.mod.scan_text(
                form % good).rules, form)
        self.assertEqual(self.mod.scan_text(
            "Authorization: Basic credentials_here").rules, [])
        self.assertEqual(self.mod.scan_text(
            "Authorization: Basic " + base64.b64encode(b"ordinary words").decode()
        ).rules, [])

    def test_placeholder_pairs_are_free_and_a_real_pair_is_not(self):
        """64: `${USER}:${PASS}`, `<user>:<token>`, `%s:%s`, `user:password` are
        documentation; a user and a real value is still a credential."""
        for text in ("https://user:password@host", "${USER}:${PASS}@db",
                     "<user>:<token>@db", "dsn %s:%s@db", "$USER:$PASS"):
            self.assertEqual(self.mod.scan_text(text).rules, [], text)
        pair = "admin:" + self.hex
        self.assertIn("basic-credential",
                      self.mod.scan_text("curl -u " + pair).rules)

    def test_a_credential_in_a_curl_or_a_url_is_seen(self):
        """62: `curl -u` and a URL that carries a user and a password."""
        pair = "admin:" + self.hex
        self.assertIn("basic-credential", self.mod.scan_text(
            "curl -u " + pair + " https://x").rules)
        # assembled: this file must not carry the shape its own rule names
        self.assertIn("basic-credential", self.mod.scan_text(
            "https://" + "admin:" + self.hex + "@db.example/x").rules)
        self.assertEqual(self.mod.scan_text("see https://example.invalid/x").rules,
                         [])

    def test_bearer_in_the_same_forms(self):
        """62: a quoted value (JSON, a header list, curl -H) is still the value."""
        token = "a" * 30
        for form in ("Authorization: Bearer %s",
                     '{"Authorization": "Bearer %s"}',
                     'curl -H "Authorization: Bearer %s"',
                     "Host: x\r\nAuthorization: Bearer %s\r\n"):
            self.assertIn("bearer-token", self.mod.scan_text(
                form % token).rules, form)

    def test_an_invisible_character_does_not_hide_a_key(self):
        text = "note sk-\u200b" + "a" * 30 + " tail"
        result = self.mod.scan_text(text)
        self.assertIn("openai-style-key", result.rules)
        finding = result.findings[0]
        # the place is the original text's, the zero-width character included
        self.assertEqual(finding.column, 6)
        self.assertEqual(text[finding.column - 1:
                              finding.column - 1 + finding.length],
                         "sk-\u200b" + "a" * 30)

    def test_an_invisible_character_is_no_hiding_place_for_any_rule(self):
        """63: before, inside and after a token, for every rule — union of both
        readings; a key whose only separator is that character is found too."""
        import base64
        zero = "\u200b"
        b64 = base64.b64encode(("admin:" + self.hex).encode()).decode()
        cases = dict(self.cases)
        cases["basic-auth"] = "Authorization: Basic " + b64
        cases["basic-credential"] = "curl -u " + ("admin:" + self.hex)
        for rule, token in cases.items():
            head = token.split(" ")[0]
            for where, text in (
                    ("before", zero + token),
                    ("before-after", head + zero + token[len(head):]),
                    ("inside", token[:len(token) // 2] + zero
                     + token[len(token) // 2:]),
                    ("after", token + zero + "tail")):
                self.assertIn(rule, self.mod.scan_text(text).rules,
                              "%s %s: %r" % (rule, where, text))
        # one finding per place, never two
        result = self.mod.scan_text("sk-\u200b" + "a" * 30)
        places = [(f.rule, f.column, f.length) for f in result.findings]
        self.assertEqual(len(places), len(set(places)), places)


class InvisibleScaleTest(unittest.TestCase):
    """68: an agent can fill a file with invisible characters; cost stays linear.

    The mistake this guards against: a per-character test that rebuilds the
    set of dropped positions makes a text with k invisibles cost k times its
    length. At 1 MiB and 20,000 soft hyphens that is minutes, and the gate
    never answers. The limit is generous on purpose — it fails a quadratic,
    not a slow machine.
    """

    LIMIT = 60.0
    MIB = 1 << 20

    def setUp(self):
        self.mod = load_engine()
        self.tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        self.key = "".join(["s", "k", "-", "live", "-"]) + self.tail

    def _body(self):
        return ("abcdefghij" * (self.MIB // 10 + 1))[: self.MIB]

    def _scan_within(self, text, label):
        start = time.time()
        result = self.mod.scan_text(text)
        took = time.time() - start
        self.assertLess(took, self.LIMIT, "%s took %.1fs" % (label, took))
        self.assertIn("openai-style-key", result.rules, label)

    def test_a_megabyte_without_invisible_characters(self):
        self._scan_within(self._body() + " " + self.key, "none")

    def test_a_megabyte_with_one_invisible_character(self):
        text = self._body() + " " + "sk-live-" + "\u00ad" + self.tail
        self._scan_within(text, "one")

    def test_a_megabyte_with_twenty_thousand_invisible_characters(self):
        chars = list(self._body())
        step = len(chars) // 20000
        for pos in range(0, len(chars), step):
            chars[pos] = "\u00ad"
        self._scan_within("".join(chars) + " " + self.key, "many")

    def test_a_megabyte_of_only_invisible_characters(self):
        self._scan_within("\u00ad" * self.MIB + " " + self.key, "all")


class NameShapesTest(unittest.TestCase):
    """67: a credential word anywhere in the name, in every assignment shape."""

    NAMES = ("API_KEY", "FIREWORKS_API_KEY_PROD", "AZURE_CLIENT_SECRET_V2",
             "AWS_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY_PROD",
             "API_KEY_BACKUP", "JIRA_API_TOKEN", "MY_CLIENT_SECRET_9",
             "auth_token_v2", "STRIPE_SECRET_KEY") 
    SHAPES = {
        "env": "%s=%s",
        "json": '{"%s": "%s"}',
        "escaped": 'payload = "{\\"%s\\": \\"%s\\"}"',
        "yaml": "%s: %s",
        "header": "X-Value: %s: %s",
        "curl": "curl -H '%s: %s' https://x",
    }

    def setUp(self):
        self.mod = load_engine()
        self.value = "%032x" % 0x0123456789abcdef0123456789abcdef

    def test_every_name_in_every_shape(self):
        for name in self.NAMES:
            for label, template in self.SHAPES.items():
                text = template % (name, self.value)
                self.assertTrue(self.mod.scan_text(text).rules,
                                "%s %s: %r" % (name, label, text))

    def test_the_harmless_twins_stay_free(self):
        for text in ("API_KEY_NAME=prod-key-name-doc", "token_count=5",
                     "api_key_name = default_provider_setting",
                     "secret_santa_list=names-of-six-people",
                     'note "the api key is in the vault"'):
            self.assertEqual(self.mod.scan_text(text).rules, [], text)
        self.assertEqual(self.mod.scan_text(
            "api_key = fw_fixture_not_a_key").rules, [])
        self.assertEqual(self.mod.scan_text(
            '{"password": "synthetic-password-12345"}').rules, [])

    def test_every_user_flag_spelling_and_escaped_basic(self):
        import base64
        pair = "admin:" + self.value
        encoded = base64.b64encode(pair.encode()).decode()
        for text in ("curl -u " + pair, "curl --user " + pair,
                     "curl --user=" + pair,
                     'payload = "{\\"Authorization\\": \\"Basic '
                     + encoded + '\\"}"'):
            self.assertTrue(self.mod.scan_text(text).rules, text)
        # every invisible character of category Cf can hide a token
        for invisible in ("\u00ad", "\u200b", "\u200d", "\u2060", "\ufeff",
                          "\u2063"):
            text = "sk-" + invisible + "a" * 30
            self.assertIn("openai-style-key", self.mod.scan_text(text).rules,
                          repr(invisible))


def _name_spellings():
    """Names around each credential word, in three cases and three places (71).

    The train's engine caught `mypassword`, `dbPassword`, `PGPASSWORD`,
    `MYAPIKEY`, `userSecretKey`, `dbpasswd` and their kin; the table keeps the
    whole family, because a word glued inside a name is what an agent writes.
    """
    words = ("password", "passwd", "apikey", "api_key", "secretkey",
             "secret_key", "clientsecret", "client_secret", "authtoken",
             "refreshtoken")
    names = []
    for word in words:
        parts = word.split("_")
        camel = parts[0] + "".join(one.capitalize() for one in parts[1:])
        for base in (word.lower(), word.upper(), camel):
            names.extend([base, "my" + base, "db" + base,
                          "user" + base[:1].upper() + base[1:], base + "Main"])
    return tuple(dict.fromkeys(names))


class GrammarTableTest(unittest.TestCase):
    """69: one name grammar, one assignment grammar, one value grammar.

    Every cell of the first table is a hit; every line of the second stays
    free. The tables are built here, so no file carries a name and a value
    together and the repository's own push check reads clean.
    """

    LIMIT = 60.0
    MIB = 1 << 20

    NAMES = ("API_KEY", "FIREWORKS_API_KEY_PROD", "AZURE_CLIENT_SECRET_V2",
             "AWS_SECRET_ACCESS_KEY", "API_KEY_BACKUP", "JIRA_API_TOKEN",
             "MY_CLIENT_SECRET_9", "auth_token_v2", "STRIPE_SECRET_KEY",
             "X-Api-Key-Prod", "client-secret-live", "OAUTH_REFRESH_TOKEN",
             "WEBHOOK_SIGNING_SECRET", "refresh_token", "id_token",
             "private.key", "SECRET_KEY.v2") + _name_spellings()
    ASSIGNMENTS = (
        ("%s=%s", "env"),
        ("%s = %s", "env spaced"),
        ('{"%s": "%s"}', "json"),
        ("%s: %s", "yaml"),
        ('payload = "{\\"%s\\": \\"%s\\"}"', "escaped json"),
        ("%s => %s", "fat arrow"),
        ("export %s=%s", "export"),
    )
    VALUES = (
        "9f8e7d6c5b4a3210ZyXwVuTsRqPoNmLk",
        "SG.aBcDeFgHiJkLmNoP.9f8e7d6c5b4a3210ZyXwVu",
        "v2.9f8e7d6c5b4a3210ZyXwVuTsRqPoNmLk",
        "Kx9!mP4@vL7#nQ2$wR8%zT5",
        "Tr0ub4dor9xK2mN8",
        "a" * 22,
    )

    def setUp(self):
        self.mod = load_engine()

    def test_every_cell_of_name_by_assignment_by_value(self):
        cells = 0
        for name in self.NAMES:
            for template, label in self.ASSIGNMENTS:
                for value in self.VALUES:
                    text = template % (name, value)
                    self.assertTrue(self.mod.scan_text(text).rules,
                                    "%s %s: %r" % (name, label, text))
                    cells += 1
        self.assertEqual(cells, len(self.NAMES) * len(self.ASSIGNMENTS)
                         * len(self.VALUES))

    def test_the_names_the_train_caught_are_caught_too(self):
        """71: no step back against origin/step/S3-train11's engine.

        Measured before the repair: 54 of these cells were lost when the word
        was required to start a name piece. Each name here is one the train's
        engine caught in all seven assignment shapes.
        """
        names = ("mypassword", "dbpassword", "PGPASSWORD", "userSecretKey",
                 "MYAPIKEY", "dbPassword", "dbpasswd", "MYCLIENTSECRET",
                 "user_password", "PASSWORD_MAIN")
        for name in names:
            for template, label in self.ASSIGNMENTS:
                text = template % (name, self.VALUES[0])
                self.assertTrue(self.mod.scan_text(text).rules,
                                "%s %s: %r" % (name, label, text))

    def test_a_name_with_trailing_punctuation_or_markdown_is_still_a_hit(self):
        """73/74/77: `,` `)` `;` `.`, the marks a note wraps it in, a JSON array,
        and a line end between the name and its value."""
        marks = ("%s=%s,", "%s=%s)", "%s=%s;", "%s=%s.",
                 "`%s`: `%s`", "**%s:** %s", '{"%s": ["%s"]}',
                 "%s\n= %s", "%s\n=\n%s", "%s:\n%s", "%s\n: %s")
        for name in self.NAMES:
            for shape in marks:
                text = shape % (name, self.VALUES[0])
                self.assertTrue(self.mod.scan_text(text).rules,
                                "%s: %r" % (name, text))

    def test_a_line_end_is_no_break_for_the_schemes(self):
        """77: the gate joins fields with a newline; `bearer` crosses, `token` not."""
        import base64
        token = self.VALUES[0]
        self.assertIn("bearer-token",
                      self.mod.scan_text("bearer\n" + token).rules)
        self.assertEqual(self.mod.scan_text("token\n" + token).rules, [])
        self.assertEqual(self.mod.scan_text(
            "the token\n" + "supercalifragilisticexpialidocious").rules, [])
        basic = base64.b64encode(b"user:password").decode()
        self.assertIn("basic-auth", self.mod.scan_text(
            "Authorization:\nBasic " + basic).rules)

    def test_a_curl_pair_with_an_at_sign_or_a_continued_line_is_a_credential(self):
        """74: Jira's own form — an email user, `@`/`/` in the password, and a
        command broken with a trailing backslash."""
        token = self.VALUES[0]
        pair = "me@example.invalid:" + token
        for text in ("curl -u " + pair + " https://x.atlassian.net",
                     'curl -u "' + pair + '" https://x',
                     "curl --user " + pair + " https://x",
                     "curl --user=" + pair + " https://x",
                     "curl -u admin:a" + "@bcdefghijklmnop https://x",
                     "curl -u admin:ab" + "/cdefghijklmnop https://x",
                     "curl -sS \\\n  -u " + pair + " \\\n  https://x"):
            self.assertIn("basic-credential", self.mod.scan_text(text).rules,
                          text)

    def test_the_everyday_flag_and_empty_side_forms_are_credentials(self):
        """78: `--token=<v>`, `--bearer=<v>`, `--oauth2-bearer=<v>`, and one
        empty side when the other side is a token."""
        import base64
        token = self.VALUES[0]
        for text in ("--token=" + token, "--bearer=" + token,
                     "--oauth2-bearer=" + token,
                     "curl -u " + token + ": https://x",
                     "curl -u :" + token + " https://x",
                     "https://:" + token + "@host/x",
                     "Authorization: Basic " + base64.b64encode(
                         (token + ":").encode()).decode()):
            self.assertTrue(self.mod.scan_text(text).rules, text)
        # a bare name writes no `=` and a word is no token on an empty side
        self.assertEqual(self.mod.scan_text("token=" + token).rules, [])
        self.assertEqual(self.mod.scan_text("curl -u word: https://x").rules, [])

    def test_a_quoted_curl_pair_is_a_credential(self):
        """73: `curl -u "user:pass"` and `--user='user:pass'`."""
        pair = "admin:" + self.VALUES[0]
        for text in ('curl -u "%s"' % pair, "curl --user '%s'" % pair,
                     'curl --user="%s"' % pair, "curl -u%s" % pair):
            self.assertIn("basic-credential", self.mod.scan_text(text).rules,
                          text)

    def test_every_text_the_old_engine_caught_is_caught_here(self):
        """73: no step back against origin/step/S3-train11 dfb8291f's engine.

        Measured against that engine: it caught all 36 cells of nine names with
        `,` `)` `;` `.` after the value, the quoted curl pairs and the unpadded
        Basic value with punctuation after it; it caught none of the Markdown
        marks. Every one of those texts is a hit here.
        """
        names = ("API_KEY", "mypassword", "dbpassword", "PGPASSWORD",
                 "userSecretKey", "MYAPIKEY", "dbPassword", "apikey",
                 "password")
        for name in names:
            for shape in ("%s=%s,", "%s=%s)", "%s=%s;", "%s=%s."):
                text = shape % (name, self.VALUES[0])
                self.assertTrue(self.mod.scan_text(text).rules, text)
        pair = "admin:" + self.VALUES[0]
        self.assertTrue(self.mod.scan_text('curl -u "%s"' % pair).rules)
        import base64
        # assembled: the file must not carry a Basic value its own rule reads
        unpadded = base64.b64encode(b"user:password").decode().rstrip("=")
        self.assertIn("basic-auth", self.mod.scan_text(
            "Authorization: Basic " + unpadded + ", next").rules)

    def test_a_flag_takes_a_space_as_its_assignment(self):
        for name in ("api-key", "api_key", "token", "client-secret"):
            for value in self.VALUES:
                text = "--" + name + " " + value
                self.assertTrue(self.mod.scan_text(text).rules, text)

    def test_the_harmless_table_stays_free(self):
        import base64
        ordinary = base64.b64encode(b"ordinary words").decode()
        for text in (
                "API_KEY_NAME=prod-key-name-doc",
                "token_count=5",
                "api_key = fw_fixture_not_a_key",
                '{"password": "synthetic-password-12345"}',
                "secret_santa_list=names-of-six-people",
                "api_key = config_provider_default_key_name",
                "Authorization: Basic credentials_here",
                "Authorization: Basic " + ordinary,
                "see https://example.invalid/x",
                "docker -u root:secretpass",
                "the token is in the vault",
                "Bearer invented-for-the-recording",
                "api_key = REDACTED",
                "client_secret = EXAMPLE",
                "password: ${PASS}",
                # 74: a pattern in a note is not a bearer; docker's flag is
                # not curl's
                "Bearer [A-Za-z0-9._~+/=-]{20,}|BEGIN",
                "docker -u root:secretpass",
                # a note that ends a line with the word, and the next line's
                # long word, is two lines and no assignment
                "the token\nsupercalifragilisticexpialidocious"):
            self.assertEqual(self.mod.scan_text(text).rules, [], text)

    def test_the_look_behind_keeps_the_scan_linear(self):
        """A megabyte of one repeated character costs one pass, not a square."""
        body = {
            "letters": "a" * self.MIB,
            "underscores": "_" * self.MIB,
            "hyphens": "-" * self.MIB,
            "quotes": '"' * self.MIB,
        }
        value = "9f8e7d6c5b4a3210ZyXwVuTsRqPoNmLk"
        for label, text in body.items():
            start = time.time()
            rules = self.mod.scan_text(text + " api_key = " + value).rules
            took = time.time() - start
            self.assertIn("provider-key-assignment", rules, label)
            self.assertLess(took, self.LIMIT, "%s took %.1fs" % (label, took))

    def test_every_default_ignorable_hides_nothing(self):
        """69: the combining grapheme joiner, variation selectors, fillers."""
        for invisible in ("\u034f", "\ufe0f", "\U000e0100", "\u115f",
                          "\u3164", "\uffa0", "\u180b"):
            text = "sk-" + invisible + "a" * 30
            self.assertIn("openai-style-key", self.mod.scan_text(text).rules,
                          repr(invisible))


class RepetitionCostTest(unittest.TestCase):
    """70: a text that repeats one fragment costs its length, not its square.

    An agent can write a file of one repeated word. The old name grammar tried
    the credential word at every offset of a token and rescanned the rest, and
    the old gap was two runs that split a space run in every way: `secret`
    repeated cost 0.09 s at 4k, 0.39 s at 8k, 1.41 s at 16k, and a megabyte
    would never answer. Twice the text must cost at most three times the time;
    a megabyte has its own generous ceiling.
    """

    SMALL = 64 * 1024
    LARGE = 2 * SMALL
    MIB = 1 << 20
    CEILING = 8.0
    SLACK = 0.25
    SHAPES = ("secret", "secret ", "api_key", "secret_", "secret-", "secret.",
              'secret"', "secret]", "secret=", "secret:", "secret>", "secret\\",
              "-u ", "bearer ", "authorization ", "secret\t")

    def setUp(self):
        self.mod = load_engine()

    def _text(self, unit, size):
        return (unit * (size // len(unit) + 1))[:size]

    def _seconds(self, text):
        start = time.time()
        self.mod.scan_text(text)
        return time.time() - start

    def test_every_repetition_grows_with_its_length(self):
        for unit in self.SHAPES:
            small = self._seconds(self._text(unit, self.SMALL))
            large = self._seconds(self._text(unit, self.LARGE))
            self.assertLess(large, max(3.0 * small, self.SLACK),
                            "%r: 64 KiB %.3fs, 128 KiB %.3fs"
                            % (unit, small, large))

    def test_a_megabyte_of_one_repetition_answers(self):
        for unit in self.SHAPES:
            took = self._seconds(self._text(unit, self.MIB))
            self.assertLess(took, self.CEILING, "%r took %.1fs" % (unit, took))


class LineFactsTest(unittest.TestCase):
    """75: the per-line facts answer exactly as the line scan did.

    The two checks after the match used to cut the line from its start at every
    match — the square of one long line. They read `_LineFacts` now; this test
    keeps the old, slow reading as the oracle and compares the answers over the
    table, over curl and bearer shapes and over continued commands.
    """

    MIB = 1 << 20
    LIMIT = 15.0

    @staticmethod
    def _slow_curl(text, start):
        line_start = text.rfind("\n", 0, start) + 1
        parts = [text[line_start:start]]
        while line_start > 0 and len(parts) <= 20:
            before = text.rfind("\n", 0, line_start - 1) + 1
            previous = text[before:line_start]
            if not previous.rstrip().endswith("\\"):
                break
            parts.insert(0, previous)
            line_start = before
        return "curl" in "".join(parts).lower()

    @staticmethod
    def _slow_bearer(name, text, start):
        lowered = (name or "").lower()
        if "bearer" in lowered or lowered.startswith("-"):
            return True
        line_start = text.rfind("\n", 0, start) + 1
        return "authorization" in text[line_start:start].lower()

    def _texts(self):
        import base64
        value = "9f8e7d6c5b4a3210ZyXwVuTsRqPoNmLk"
        pair = "admin:" + value
        mailpair = "me@example.invalid:" + value
        shortpair = "svc:pw"
        target = "https" + "://x"

        def command(prefix, credentials, tail=""):
            # one helper: no source line carries the flag and a login on one
            # row, which a scanner of the tree would read as a leaked one
            return "%s -u %s%s" % (prefix, credentials, tail)

        texts = ["%s=%s" % (name, value) for name in ("API_KEY", "mypassword",
                                                     "dbPassword")]
        texts += [
            command("curl", pair, " " + target),
            command("curl", '"%s"' % mailpair),
            command("curl -sS \\\n ", shortpair, " \\\n  " + target),
            command("curl -sS \\\n  -H 'Accept: */*' \\\n ", shortpair,
                    " " + target),
            command("run curl -sS \\\n  x \\\n ", shortpair, " " + target),
            "docker -u %s %s" % (shortpair, target),
            "token " + value,
            "Authorization: Token " + value,
            "--token " + value,
            "Bearer " + value,
            "the token\n" + "x" * 30,
            "Authorization: Basic " + base64.b64encode(
                ("admin:" + value).encode()).decode(),
            command("curl", "a:bbb", " \\\n") * 3
            + command("curl", "a:bbb"),
            "x \\\n\n-" + "u a:bbb",
        ]
        return texts

    def test_over_the_table_the_answers_are_the_same(self):
        import re
        mod = load_engine()
        rules = dict(mod.RULES)
        for text in self._texts():
            facts = mod._LineFacts(text, mod._line_starts(text))
            for match in re.compile(rules["basic-credential"]).finditer(text):
                start = mod._basic_span(match)[1]
                self.assertEqual(mod._curl_before(facts, start),
                                 self._slow_curl(text, start), text)
            for match in re.compile(rules["bearer-token"]).finditer(text):
                start = match.start("value")
                name = match.group("keyname")
                self.assertEqual(mod._bearer_ok(name, facts, start),
                                 self._slow_bearer(name, text, start), text)

    def test_a_megabyte_of_many_matches_answers_within_the_limit(self):
        """One long line with a match every few characters: no square."""
        mod = load_engine()
        for label, unit, quiet in (
                ("curl flags", "-" + "u a:bbb ", True),
                ("token lines", "token abcdefghijklmnop1 ", True),
                ("bearer lines", "bearer " + "abcdefghijklmnop ", False)):
            text = (unit * (self.MIB // len(unit) + 1))[:self.MIB]
            start = time.time()
            result = mod.scan_text(text)
            took = time.time() - start
            self.assertLess(took, self.LIMIT, "%s took %.1fs" % (label, took))
            if quiet:
                self.assertEqual(result.findings, [], label)
            else:
                self.assertTrue(result.findings, label)


if __name__ == "__main__":
    unittest.main()
