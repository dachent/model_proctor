#!/usr/bin/env python3
"""scan_engine — the one scan engine behind the transcript/env scanner (STO-4)
and `outbound_scan` (STO-6, R10: one engine, two callers).

The engine is a pattern set plus a reviewed allowlist. It reports *where* a
secret-shaped string sits (rule, path, line, column, length) and never the
matched text: a finding travels into incident records, receipts and logs, and
none of those may become a second copy of the secret.

Three properties the controls depend on:

  * **Counts, not silence.** A tree scan counts files found, read and failed;
    a file that could not be read is a failure (CTL-2's shape), and a scan that
    read less than it found never reports "clean".
  * **The allowlist is narrow and named.** `ALLOW_RULES` covers a whole token
    (a ticket key, a digest, a UUID); `ALLOW_MARKERS` covers a reviewed marker
    inside a key-shaped value (`REDACTED`, `EXAMPLE`). A project may add both
    through its `data_policy` (STO-7).
  * **A policy decides, not the engine.** `data_policy.fail_closed` says
    whether a hit blocks; an invalid policy or a scan failure always refuses.
    The one key the plan puts beside the scan's own — what may be published and
    where — is `data_policy.publish`, validated here with the rest so a project
    config and an outbound write cannot disagree about it (R18, plan line 178).
    An unknown key is still refused.

`Engine` is the scanner object `core/outbound_scan.py` hands an outbound body
to: `.scan(op, target, body=, policy=)` -> `Verdict(allowed, reason)`, with the
reason naming rules and counts only.

Stdlib only, Python 3.10.
"""
import json
import os
import re
from collections.abc import Mapping

SCHEMA = "bvh.scan/v1"
ENGINES = ("secret-engine/v1",)
# `publish` is the one key the plan puts in `data_policy` beyond the scan's own:
# what may be published and where (plan line 178, R18). It is validated here,
# with the rest of the policy, so a project config and an outbound write cannot
# disagree about it. An unknown key is still refused.
POLICY_KEYS = ("scan", "fail_closed", "allow", "allow_markers", "pattern_sets",
               "publish")
PUBLISH_KEYS = ("surfaces", "targets")
# The outbound writes STO-6 names, and nothing else: plan publish, tracker/PR
# comment, status write, chain-head anchor, custody or evidence export.
PUBLISH_SURFACES = ("plan", "comment", "status", "anchor", "export")

SCANNER_UNWIRED = "scanner_unwired"
SCAN_HIT = "secret_hit"
SCAN_INCOMPLETE = "scan_incomplete"
POLICY_REFUSED = "policy_refused"

# Provider credential shapes. Each rule is a regex with no back-reference into
# the matched text: findings keep only the rule name and the position.
_WORD = "KEY"      # a name in the join: no constant folding (54)

RULES = (
    # 58: a letter or digit before a token is part of its name, `_` is a
    # separator — `\b` misses `prod_sk-…` (an underscore is a word character),
    # so every shaped rule uses look-arounds instead.
    ("aws-access-key-id",
     r"(?<![A-Za-z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ("github-token",
     r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})(?![A-Za-z0-9])"),
    ("openai-style-key",
     r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
    ("slack-token",
     r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9])"),
    ("google-api-key",
     r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9])"),
    ("private-key-block",
     r"-----BEGIN [A-Z ]*(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )*PRIVATE KEY-----"),
    # the SSH Communications / SecureCRT shape: four dashes, spaces, a digit
    # Assembled through a NAME, not by `+` on two literals: the compiler folds
    # those, and then the bytecode carries the very shape this rule refuses
    # (54). The value is unchanged, byte for byte.
    ("ssh2-private-key",
     r"---- BEGIN SSH2 (?:ENCRYPTED )?PRIVATE " + _WORD + " ----"),
    # assembled: this module must not carry the shape its own rule names
    ("pgp-private-key",
     r"-----BEGIN PGP PRIVATE " + _WORD + " BLOCK-----"),
    # 62: the same forms the table drives — JSON (`{"Authorization": "Basic …"}`),
    # a header list, `curl -H`; the DECODED user:password decides, so ordinary
    # words after Basic stay free
    ("basic-auth",
     r'(?i)[\\\"\']?authorization[\\\"\']*\s*[=:]\s*[\\\"\']*basic\s*[\\\"\']*'
     r'(?P<value>[A-Za-z0-9+/=]{8,})'),
    # 62: `curl -u`, and a URL that carries a user and a password before its host
    ("basic-credential",
     r'(?i)(?:curl\s[^\n]{0,80}?(?<![A-Za-z0-9])'
     r'(?:-u|--user)(?:[=\s]+)[\"\']?|'
     r'(?<![A-Za-z0-9])[a-z][a-z0-9+.-]{1,12}://)'
     r'(?P<value>[^:/\s@\"\']+:[^@\s/\"\']{3,})'),
    # 62: the value follows a space in every real form (bare, JSON, a header
    # list, curl -H); a quote is part of the text, not of the token
    ("bearer-token",
     r"(?i)(?<![A-Za-z0-9])bearer\s+"
     r"(?P<value>[A-Za-z0-9._~+/=-]{20,})"),
    # A closing quote or bracket between the name and the sign is part of the
    # name's form (JSON, a dict, a subscript), and a space may sit before it.
    # 67: a credential WORD anywhere in the assigned name — a prefix, a suffix,
    # digits around it — because the name is the part that says what the value is
    # (`FIREWORKS_API_KEY_PROD`, `AZURE_CLIENT_SECRET_V2`, `API_KEY_BACKUP`,
    # `JIRA_API_TOKEN`). No trailing boundary: `_PROD` is part of the name.
    ("aws-secret-access-key",
     r'(?i)(?<![A-Za-z0-9_])[A-Za-z0-9_]*aws_?secret_?access_?key[A-Za-z0-9_]*'
     r'\s*[\\"\'\]\)}]*\s*[=:]\s*[\\"\']*'
     r'(?P<value>[A-Za-z0-9/+=]{40})'),
    ("provider-key-assignment",
     r'(?i)(?<![A-Za-z0-9_])[A-Za-z0-9_]*'
     r'(?:api[_-]?key|apikey|api[_-]?token|access[_-]?token|auth[_-]?token|'
     r'bearer[_-]?token|client[_-]?secret|secret[_-]?key|access[_-]?key|'
     r'password|passwd|passphrase)[A-Za-z0-9_]*'
     r'\s*[\\"\'\]\)}]*\s*[=:]\s*[\\"\']*'
     r'(?P<value>[A-Za-z0-9_\-/+=]{20,})'),
)

# Reviewed, whole-token false patterns (R24: a ticket key or another known
# false pattern opens no incident). A finding is dropped only when one of these
# covers the finding's entire span, so a digest inside a provider key stays a
# hit.
ALLOW_RULES = (
    ("issue-key", r"\b[A-Z][A-Z0-9]{1,9}-[0-9]{1,6}\b"),
    ("hex-digest", r"\b[0-9a-fA-F]{32,}\b"),
    ("uuid", r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
             r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
)

# The vendors' own published example credentials — AWS's documented pair, and
# no other: freed only as the WHOLE token, and assembled through a name so this
# module carries no shape (59; the compiler folds plain concatenation, 54).
_PUBLISHED = "EXAMPLE"
EXAMPLES = frozenset((
    "AKIA" + "IOSFODNN7" + _PUBLISHED,
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + _PUBLISHED + "KEY",
))

# Reviewed markers inside a key-shaped value: documentation and fixtures.
ALLOW_MARKERS = ("example", "sample", "redacted", "placeholder", "dummy",
                 "not-a-real")

PATTERN_SETS = {"default": tuple(name for name, _ in RULES)}

_COMPILED = tuple((name, re.compile(pattern)) for name, pattern in RULES)
_ALLOW_COMPILED = tuple((name, re.compile(pattern)) for name, pattern in ALLOW_RULES)

# A file is read in blocks aligned to line ends: a key never spans a newline
# (none of the rules is DOTALL), so no overlap is needed and no file is ever
# read truncated. A truncated read used to report "clean" past 8 MiB.
_BLOCK_BYTES = 4 * 1024 * 1024
_SKIP_DIRS = (".git", "__pycache__", "node_modules", ".venv", "venv")


class PolicyRefused(ValueError):
    """A `data_policy` the engine will not run under (STO-7)."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class Verdict(object):
    """What `outbound_scan` reads: an explicit boolean and a reason."""

    __slots__ = ("allowed", "reason")

    def __init__(self, allowed, reason):
        self.allowed = allowed
        self.reason = reason

    def __repr__(self):
        return f"Verdict(allowed={self.allowed!r}, reason={self.reason!r})"


class Finding(object):
    """One hit. Holds the rule and the position, never the matched text."""

    __slots__ = ("rule", "path", "line", "column", "length")

    def __init__(self, rule, path="", line=0, column=0, length=0):
        self.rule = rule
        self.path = path
        self.line = line
        self.column = column
        self.length = length

    def as_dict(self):
        return {"rule": self.rule, "path": self.path, "line": self.line,
                "column": self.column, "length": self.length}

    def __repr__(self):
        return (f"Finding(rule={self.rule!r}, path={self.path!r}, "
                f"line={self.line}, column={self.column}, length={self.length})")


class ScanResult(object):
    """A scan's findings and its counts (found / read / failed)."""

    def __init__(self, findings=None, found=0, read=0, failed=0, failures=None):
        self.findings = list(findings or [])
        self.found = found
        self.read = read
        self.failed = failed
        self.failures = list(failures or [])

    @property
    def hits(self):
        return len(self.findings)

    @property
    def clean(self):
        return not self.findings and not self.failed and self.read == self.found

    @property
    def rules(self):
        return sorted({finding.rule for finding in self.findings})

    def to_dict(self):
        return {"schema": SCHEMA, "findings": [f.as_dict() for f in self.findings],
                "found": self.found, "read": self.read, "failed": self.failed,
                "failures": list(self.failures), "hits": self.hits}

    def __repr__(self):
        return (f"ScanResult(hits={self.hits}, found={self.found}, "
                f"read={self.read}, failed={self.failed})")


def _line_starts(text):
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    return starts


def _position(starts, offset):
    low, high = 0, len(starts) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if starts[middle] <= offset:
            low = middle
        else:
            high = middle - 1
    return low + 1, offset - starts[low] + 1


def _allow_patterns(allow, allow_markers):
    patterns = list(_ALLOW_COMPILED)
    for entry in allow or ():
        patterns.append(("project:%s" % entry, re.compile(entry)))
    markers = tuple(marker.lower() for marker in ALLOW_MARKERS)
    markers += tuple(str(marker).lower() for marker in (allow_markers or ()))
    return patterns, markers


def scan_text(text, allow=None, allow_markers=None, path="", reviewed=None):
    """Scan a string. Returns a ScanResult with one file read.

    A body holding NUL bytes is scanned a second time without them, and the hits
    of both count: UTF-16 without a byte order mark is valid UTF-8 with a NUL
    between every letter, so no rule sees it in its own encoding — and such a
    body is not "not text" either (a picture is bytes too).
    """
    text = decode(text) or ""
    findings = _scan_one(text, allow, allow_markers, path, reviewed)
    if chr(0) in text:
        findings = findings + _scan_one(text.replace(chr(0), ""),
                                       allow, allow_markers, path, reviewed)
        findings.sort(key=lambda f: (f.line, f.column, f.rule))
    return ScanResult(findings, found=1, read=1)


IDENTIFIER_RULES = ("provider-key-assignment", "aws-secret-access-key")


def _whole_token_marker(value, markers):
    """A marker frees a value only when the WHOLE value is a known fixture."""
    return (value or "").strip("\"'").lower() in markers


def _identifier_value(match, text, rule):
    """True for an unquoted letters-only value that reads as a name here.

    Only one arm (r40): the value has an underscore
    (`config_provider_default_key_name`). A letters-only value without one is a
    hit wherever it appears — repeated in a comment, defined once, after
    `Bearer` — because no rule can tell such a secret from a name, and the
    narrower test that tried (r39's definitions) still freed a real one written
    twice in two shapes.
    """
    if rule not in IDENTIFIER_RULES:
        return False
    value = match.groupdict().get("value")
    if not value or any(char.isdigit() for char in value):
        return False
    start = match.start("value")
    if start > 0 and text[start - 1] in "\"'":
        return False
    if not value.replace("_", "").isalpha():
        return False
    return "_" in value


# The invisible characters a copy can carry inside a token (61): stripped for
# matching only, and the finding's place is the original text's.
# 67: every invisible character of Unicode category Cf, not a hand-listed few:
# a copy can put any of them inside a token. Stripped for matching only; the
# finding's place stays the original text's. The ranges are the one source: the
# matcher and the membership set are both built from them, so a per-character
# test costs a hash lookup, never a regex call or a rebuilt set (68).
_CF_RANGES = ((0x00AD, 0x00AD), (0x0600, 0x0605), (0x061C, 0x061C),
              (0x06DD, 0x06DD), (0x070F, 0x070F), (0x08E2, 0x08E2),
              (0x180E, 0x180E), (0x200B, 0x200F), (0x202A, 0x202E),
              (0x2060, 0x2064), (0x2066, 0x206F), (0xFEFF, 0xFEFF),
              (0xFFF9, 0xFFFB), (0x110BD, 0x110BD), (0x110CD, 0x110CD),
              (0x13430, 0x13438), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
              (0xE0001, 0xE0001), (0xE0020, 0xE007F))
_CF_CLASS = "[" + "".join(
    re.escape(chr(low)) if low == high
    else re.escape(chr(low)) + "-" + re.escape(chr(high))
    for low, high in _CF_RANGES) + "]"
_CF = re.compile(_CF_CLASS)
_CF_SET = frozenset(chr(cp) for low, high in _CF_RANGES
                    for cp in range(low, high + 1))


def _cf_indexes(text):
    """(stripped text, the kept original indexes or None).

    None when the text carries no Cf character, so an ordinary file is read
    once. The kept indexes are computed once here and handed to the caller:
    rebuilding a set of dropped positions inside a per-character test made the
    cost of a text with k invisibles k times its length (68).
    """
    if _CF_SET.isdisjoint(text):
        return text, None
    kept = [i for i, ch in enumerate(text) if ch not in _CF_SET]
    return _CF.sub("", text), kept


# 64: a pair of placeholders is documentation, not a credential — `${USER}`,
# `<token>`, `%s`, `$PASS`, or a word that names the role.
_PLACEHOLDER = re.compile(
    r"^(?:\$\{?[A-Za-z_]\w*\}?|<[^<>]+>|%[A-Za-z]?|"
    r"user|username|pass|password|passwd|pwd|token|secret|key|host|url|"
    r"name|x{1,3}|\*{1,3})$", re.I)


def _placeholder_pair(value):
    """True when both sides of user:password name a role, not a secret (64)."""
    user, colon, password = (value or "").partition(":")
    if not colon:
        return False
    return bool(_PLACEHOLDER.match(user.strip())
                and _PLACEHOLDER.match(password.strip()))


def _wordish(value):
    """True for a value that is documentation words, not a random secret (67).

    `synthetic-password-12345`, `fw_fixture_not_a_key`, `SYNTHETIC-TOKEN-0000`:
    two or more short alphabetic or digit pieces; a real key is one long run.
    """
    pieces = [one for one in re.split(r"[^A-Za-z0-9]+", (value or "").strip("\"' "))
              if one]
    if len(pieces) < 2:
        return False
    return all((one.isdigit() and len(one) <= 6)
               or (one.isalpha() and len(one) <= 12) for one in pieces)


def _basic_has_secret(value):
    """True when `Authorization: Basic <value>` decodes to user:password (61).

    The decoded form decides, so ordinary words after `Basic` stay free: no
    colon, no hit; a user and a password of at least three characters is a
    credential in plain text.
    """
    import base64
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        decoded = raw.decode("utf-8", "replace")
    except (ValueError, UnicodeDecodeError):
        return False
    user, colon, password = decoded.partition(":")
    return bool(colon) and bool(user) and len(password.strip()) >= 3


def _scan_one(text, allow, allow_markers, path, reviewed=None):
    # 63: BOTH readings are scanned — the original text and, only when an
    # invisible character is there, the text with category Cf stripped.
    # Stripping alone loses a key whose only separator is that character
    # (`note` + U+200B + key), so the union is taken, one finding per place.
    stripped, kept = _cf_indexes(text)
    passes = [(text, None)]
    if kept is not None:
        passes.append((stripped, kept))
    allow_patterns, markers = _allow_patterns(allow, allow_markers)
    starts = _line_starts(text)
    findings = []
    seen = set()
    for source, indexes in passes:
        allow_spans = [match.span() for _name, allow_re in allow_patterns
                       for match in allow_re.finditer(source)]
        for rule, pattern in _COMPILED:
            for match in pattern.finditer(source):
                here_start, here_end = match.span()
                start, end = here_start, here_end
                if indexes is not None:
                    if here_start >= len(indexes):
                        continue
                    start = indexes[here_start]
                    end = ((indexes[here_end - 1] + 1)
                           if here_end > here_start else start)
                if (rule, start, end) in seen:
                    continue
                if any(a_start <= here_start and a_end >= here_end
                       for a_start, a_end in allow_spans):
                    continue
                value = match.groupdict().get("value")
                if rule == "basic-auth":
                    if not _basic_has_secret(value or ""):
                        continue
                elif rule == "basic-credential":
                    # 62: the text is already user:password (curl -u, a URL's own);
                    # 64: a pair of placeholders is documentation, not a secret
                    user, colon, password = (value or "").partition(":")
                    if not colon or not user or len(password.strip()) < 3:
                        continue
                    if _placeholder_pair(value):
                        continue
                elif value is not None:
                    if _whole_token_marker(value, markers):
                        continue
                    if rule in IDENTIFIER_RULES and _wordish(value):
                        continue
                    if _identifier_value(match, source, rule):
                        continue
                else:
                    # 59: the vendors' published example tokens are free whole, by
                    # name; a marker inside a random part is still a hit (58)
                    token = source[here_start:here_end]
                    if token in EXAMPLES:
                        continue
                    # 58 (a): a marker frees a shaped match only as a WHOLE piece —
                    # its start, its end or between two separators — never a
                    # substring of the random part (`ghp_aaaaDUMMYaaaa` is a key).
                    window = token.lower()
                    pieces = re.split(r"[^a-z0-9]+", window)
                    if any(marker in pieces for marker in markers):
                        continue
                if _reviewed(reviewed, path, rule, text[start:end]):
                    continue
                seen.add((rule, start, end))
                line, column = _position(starts, start)
                findings.append(Finding(rule, path=path, line=line, column=column,
                                       length=end - start))
    findings.sort(key=lambda f: (f.line, f.column, f.rule))
    return findings


REVIEWED_PATH = ".bvh/scan-reviewed.json"


def reviewed_entries(document):
    """[{path, rule, digest}] from a reviewed list, or [] for none/malformed."""
    rows = (document or {}).get("entries") if isinstance(document, dict) else None
    out = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        path, rule, digest = row.get("path"), row.get("rule"), row.get("digest")
        if isinstance(path, str) and isinstance(rule, str) and \
                isinstance(digest, str):
            out.append({"path": path, "rule": rule, "digest": digest})
    return out


def reviewed_path(path):
    """The one spelling of a reviewed path, or None when it names no file inside.

    `./a` and `a` are one path; an absolute path or one carrying `..` is
    refused — an entry cannot name a file outside the repository it covers.
    """
    text = (path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ":" in text[:3]:
        return None
    if ".." in text.split("/"):
        return None
    return text


def _reviewed(reviewed, path, rule, matched):
    """A finding a reviewed entry covers: same path, same rule, same bytes."""
    if not reviewed:
        return False
    import hashlib
    digest = hashlib.sha256(matched.encode("utf-8", "replace")).hexdigest()
    here = reviewed_path(path)
    if here is None:
        return False
    for entry in reviewed:
        if entry["rule"] != rule or entry["digest"] != digest:
            continue
        if reviewed_path(entry["path"]) == here:
            return True
    return False


BOMS = (("\xff\xfe".encode("latin-1"), "utf-16-le"),
        ("\xfe\xff".encode("latin-1"), "utf-16-be"),
        ("\xef\xbb\xbf".encode("latin-1"), "utf-8"))


def decode(body):
    """Text by its byte order mark, else UTF-8.

    PowerShell's older default is UTF-16 with a BOM; decoded as UTF-8 it is one
    long run of replacement characters and every rule misses. One function, used
    wherever the engine reads bytes.
    """
    if isinstance(body, str):
        return body
    for bom, codec in BOMS:
        if body.startswith(bom):
            return body[len(bom):].decode(codec, errors="replace")
    return body.decode("utf-8", errors="replace")


def _open_blocks(path, block_bytes=_BLOCK_BYTES):
    """Yield the file's decoded content in blocks that end on a line boundary."""
    with open(path, "rb") as handle:
        head = handle.read(3)
        handle.seek(0)
        for bom, _codec in BOMS:
            if head.startswith(bom):
                if bom != BOMS[2][0]:
                    # UTF-16: its newline is two bytes, so the file is read
                    # whole and decoded once, by its BOM
                    yield decode(handle.read())
                    return
                handle.seek(len(bom))
                head = b""
                break
        pending = []
        size = 0
        for line in handle:
            pending.append(line)
            size += len(line)
            if size >= block_bytes:
                block = b"".join(pending)
                yield decode(block)
                pending = []
                size = 0
        if pending:
            yield decode(b"".join(pending))


def scan_file(path, allow=None, allow_markers=None, reviewed=None):
    """Scan a whole file. An unreadable file is a failure, never 'clean'."""
    findings = []
    base_line = 1
    try:
        for block in _open_blocks(path):
            result = scan_text(block, allow=allow, allow_markers=allow_markers,
                               path=str(path), reviewed=reviewed)
            for finding in result.findings:
                findings.append(Finding(finding.rule, path=str(path),
                                        line=finding.line + base_line - 1,
                                        column=finding.column,
                                        length=finding.length))
            base_line += block.count("\n")
    except OSError as exc:
        return ScanResult(found=1, read=0, failed=1,
                          failures=[f"{path}: {type(exc).__name__}: {exc}"])
    findings.sort(key=lambda f: (f.line, f.column, f.rule))
    return ScanResult(findings, found=1, read=1)


def scan_tree(root, allow=None, allow_markers=None, skip=()):
    """Scan every file under root, counting what was found, read and failed."""
    skip_names = tuple(_SKIP_DIRS) + tuple(skip)
    result = ScanResult()
    root = str(root)
    if not os.path.isdir(root):
        result.found = 1
        result.failed = 1
        result.failures.append(f"{root}: not a directory")
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in skip_names)
        for name in sorted(filenames):
            if name in skip_names:
                continue
            target = os.path.join(dirpath, name)
            result.found += 1
            single = scan_file(target, allow=allow, allow_markers=allow_markers)
            if single.failed:
                result.failed += single.failed
                result.failures.extend(single.failures)
                continue
            result.read += 1
            result.findings.extend(single.findings)
    result.findings.sort(key=lambda f: (f.path, f.line, f.column, f.rule))
    return result


def scan_env(environ, allow=None, allow_markers=None):
    """Scan an environment: names the variable and the rule, never the value.

    A secret's name can be in the variable's NAME (`NAME=...`), so the pair is
    scanned as `NAME=VALUE`; the answer still carries the name and the rule only.
    """
    hits = []
    for name in sorted(environ):
        value = environ[name]
        if not isinstance(value, str):
            continue
        for finding in scan_text("%s=%s" % (name, value), allow=allow,
                                 allow_markers=allow_markers).findings:
            hits.append({"name": name, "rule": finding.rule})
    return hits


def validate_policy(policy):
    """Validate a project's `data_policy`; raise PolicyRefused with the reason."""
    if not isinstance(policy, Mapping):
        raise PolicyRefused(f"{POLICY_REFUSED}: policy_not_object")
    # The scan name is checked first: a policy naming a scan that is not wired
    # is the refusal that matters, whatever else the object carries (S1a's
    # permissive-policy test keeps its meaning).
    scan_name = policy.get("scan")
    if not scan_name:
        raise PolicyRefused(f"{POLICY_REFUSED}: scan_missing")
    if scan_name not in ENGINES:
        raise PolicyRefused(
            f"{SCANNER_UNWIRED}: unwired_scan: scan {scan_name!r} is not wired; "
            f"wired: {list(ENGINES)}")
    unknown = sorted(set(policy) - set(POLICY_KEYS))
    if unknown:
        raise PolicyRefused(f"{POLICY_REFUSED}: unknown_key: {unknown}")
    if "fail_closed" not in policy:
        raise PolicyRefused(f"{POLICY_REFUSED}: fail_closed_missing")
    if not isinstance(policy["fail_closed"], bool):
        raise PolicyRefused(f"{POLICY_REFUSED}: fail_closed_not_boolean")
    allow = policy.get("allow", [])
    if not isinstance(allow, (list, tuple)):
        raise PolicyRefused(f"{POLICY_REFUSED}: allow_not_list")
    for entry in allow:
        if not isinstance(entry, str):
            raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow: {entry!r}")
        if len(entry.strip()) < 2:
            # A one-character (or empty) allow pattern would drop most findings.
            raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow_too_short: {entry!r}")
        try:
            compiled = re.compile(entry)
        except re.error as exc:
            raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow: {entry!r}: {exc}")
        if compiled.match(""):
            # A pattern that matches nothing at all allows every finding.
            raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow_matches_empty: {entry!r}")
    markers = policy.get("allow_markers", [])
    if not isinstance(markers, (list, tuple)):
        raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow_markers")
    for marker in markers:
        if not isinstance(marker, str) or len(marker) < 2:
            raise PolicyRefused(f"{POLICY_REFUSED}: bad_allow_markers: {marker!r}")
    sets = policy.get("pattern_sets", ["default"])
    if not isinstance(sets, (list, tuple)) or any(
            not isinstance(name, str) or name not in PATTERN_SETS
            for name in sets):
        # a dict or a list here used to reach a set membership test and raise;
        # a policy names pattern sets by name or is refused
        raise PolicyRefused(f"{POLICY_REFUSED}: bad_pattern_sets")
    publish = _validate_publish(policy.get("publish"))
    normalized = dict(policy)
    normalized.setdefault("allow", [])
    normalized.setdefault("allow_markers", [])
    normalized.setdefault("pattern_sets", ["default"])
    normalized["publish"] = publish
    return normalized


def _validate_publish(publish):
    """The one publish key: what may be published and where (plan line 178).

    Absent is the whole of nothing — no surface is opened by omission — and the
    same shape comes back, so a caller reads one object either way.
    """
    if publish is None:
        return {"surfaces": [], "targets": []}
    if not isinstance(publish, Mapping):
        raise PolicyRefused(f"{POLICY_REFUSED}: publish_not_object")
    unknown = sorted(set(publish) - set(PUBLISH_KEYS))
    if unknown:
        raise PolicyRefused(
            f"{POLICY_REFUSED}: bad_publish: unknown key {unknown}; "
            f"known: {list(PUBLISH_KEYS)}")
    surfaces = publish.get("surfaces", [])
    if not isinstance(surfaces, (list, tuple)):
        raise PolicyRefused(f"{POLICY_REFUSED}: bad_publish: surfaces_not_list")
    for surface in surfaces:
        if not isinstance(surface, str) or surface not in PUBLISH_SURFACES:
            # a surface nobody writes would be permission for nothing, and a
            # typo would silently publish nothing
            raise PolicyRefused(
                f"{POLICY_REFUSED}: bad_publish: surface {surface!r} is not one "
                f"of {list(PUBLISH_SURFACES)}")
    if len(set(surfaces)) != len(surfaces):
        raise PolicyRefused(f"{POLICY_REFUSED}: bad_publish: duplicate_surface")
    targets = publish.get("targets", [])
    if not isinstance(targets, (list, tuple)):
        raise PolicyRefused(f"{POLICY_REFUSED}: bad_publish: targets_not_list")
    for target in targets:
        if not isinstance(target, str) or not target.strip():
            raise PolicyRefused(
                f"{POLICY_REFUSED}: bad_publish: target {target!r} is not a "
                f"non-empty name")
    return {"surfaces": list(surfaces), "targets": list(targets)}



def _body_text(body):
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body
    try:
        return json.dumps(body, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(body)


class Engine(object):
    """The scanner `outbound_scan` calls: a policy plus the rules."""

    name = "secret-engine/v1"
    unwired = False

    def __init__(self, policy):
        self.policy = validate_policy(policy)

    def scan(self, op, target, body=None, policy=None):
        try:
            active = validate_policy(policy) if policy is not None else self.policy
        except PolicyRefused as exc:
            return Verdict(False, str(exc))
        result = scan_text(_body_text(body), allow=active["allow"],
                           allow_markers=active["allow_markers"],
                           path=str(target or ""))
        if result.failed:
            return Verdict(False, f"{SCAN_INCOMPLETE}: {result.failed} read(s) "
                                  f"failed of {result.found} for {target}")
        if not result.findings:
            return Verdict(True, "clean: 0 hits")
        rules = ", ".join(result.rules)
        if active["fail_closed"]:
            return Verdict(False, f"{SCAN_HIT}: {result.hits} hit(s) ({rules})")
        return Verdict(True, f"policy permits: {result.hits} hit(s) recorded "
                             f"({rules})")


def engine_for(policy):
    return Engine(policy)
