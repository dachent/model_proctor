"""Credential, patient-record, SSN and out-dir shape checks, shared by the tracker modules.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/outbound_shape.py
adaptations: packages/arguspilot/README.md (the port record); the module is taken
because the source's pull request 3 lifted the credential and patient-data shape
checks out of the council module, which this step cuts.

Moved verbatim out of council_packet (Plan 2, Task 3) so the publish and receipt shape checks do not
depend on the council modules; behaviour is unchanged. council_packet re-exports every name.
"""
import csv
import os
import re

# Credential-shaped literals. Round-E: the plain `sk-` pattern required 16+
# UNBROKEN alphanumerics, so a normal hyphenated provider token such as
# `Bearer sk-or-v1-<hex>` sailed through. The added patterns catch known
# provider-prefixed shapes and any long hyphenated sk- token shape. C3: the
# JSON-quoted form — `"api_key": "value"`, also `"bearer"`, `"secret"`,
# `"password"`, `"access_token"`, single- or double-quoted, any spacing —
# evaded the first pattern because the KEY's closing quote sat between the
# key and the `:`/`=` the pattern required; a quoted key with a quoted value
# (>= 12 chars, any characters, so base64 `+/=` values are caught too) now
# refuses. C4 (wave 8): the GitHub fine-grained PAT prefix (`github_pat_`
# + 20+ word chars) and the Slack bot-token prefix (`xoxb-` + 10+ token
# chars) join ghp_ as known provider shapes; the length floors keep prose
# that merely MENTIONS the prefix ("the github_pat_ prefix marks PATs")
# clean.
CREDS = [re.compile(p) for p in [
    r"(?i)\b(api[_-]?key|bearer|secret|password|access[_-]?token)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}",
    r"(?i)[\"'](api[_-]?key|bearer|secret|password|access[_-]?token)[\"']\s*:\s*[\"'][^\"']{12,}[\"']",
    r"\bsk-[A-Za-z0-9]{16,}", r"\bghp_[A-Za-z0-9]{20,}",
    r"\bsk-(?:or|ant|proj|admin|sd|fp)-(?:v\d+-)?[A-Za-z0-9_\-]{16,}",
    r"\bsk-[A-Za-z0-9_\-]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bxoxb-[A-Za-z0-9][A-Za-z0-9\-]{9,}"]]
# C7: credential and patient-record SHAPES refused in packet files and the
# brief, each with its own reason code. PEM private-key blocks (any key
# family, case-insensitive so a lowercased marker cannot evade); JWT-shaped
# `Authorization: Bearer <three-segment eyJ... JWT>` headers; any other long
# Bearer token form (the round-E CREDS patterns only catch `bearer[:=]x`, not
# `Bearer <token>`); and patient-record headers — a Patient Name / DOB / MRN /
# Patient ID / medical-record label carrying a value.
PEM_PRIVATE_KEY = re.compile(
    r"(?i)-----\s*begin[a-z0-9 ]*private key[a-z0-9 ]*-----")
JWT_BEARER = re.compile(
    r"(?i)\bauthorization\b\s*[:=]\s*['\"]?\s*bearer\s+"
    r"eyj[a-z0-9_-]{6,}\.[a-z0-9_-]{6,}\.[a-z0-9_-]{6,}")
BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+[a-z0-9_\-+/=.]{20,}")
PATIENT_HEADER = re.compile(
    r"(?i)\b(?:patient\s*(?:name|id)|medical\s*record\s*(?:number|no|nbr)|mrn|dob)"
    r"\b\s*[:=]\s*\S")
# C6: TABULAR patient headers. PATIENT_HEADER catches a patient label
# CARRYING a value (`Patient Name: John`), but a CSV/TSV patient-export
# header row — `Patient Name,DOB,MRN,Patient ID` — carries bare labels with
# no `:`/`=` value and sailed through. tabular_patient_header() detects a
# single line that is a delimited (CSV/TSV-family: comma, tab, semicolon,
# pipe) header row carrying >= 2 DISTINCT patient-record labels as EXACT
# fields, in any order, with or without a trailing `:`/`=` on the label
# (and with underscores folded, so `patient_name,dob` counts too). The
# >= 2 DISTINCT exact-field threshold keeps prose clean: a sentence merely
# mentioning "dob, mrn and patient id" never splits into exact label fields.
# C2 (round J): the credential-token labels (client_secret / refresh_token
# / oauth_token / access_token) join the set — a `client_secret,
# refresh_token` export header row is exactly as sensitive as a patient
# one — and every label also matches in its camel-case spelling
# (`patientName,dob`): _norm_header_field lowercases and folds underscores
# but never splits camel-case, so the space-free folded spellings
# (`patientname`, `clientsecret`, ...) are listed explicitly.
TABULAR_PATIENT_LABELS = frozenset((
    "patient name", "patient id", "patient ssn", "date of birth", "dob", "mrn",
    "medical record number", "medical record no", "medical record nbr", "ssn",
))
TABULAR_CREDENTIAL_LABELS = frozenset((
    "client secret", "refresh token", "oauth token", "access token",
    "auth token", "id token", "api key", "secret key",
))
_TABULAR_SOURCE_LABELS = TABULAR_PATIENT_LABELS | TABULAR_CREDENTIAL_LABELS
TABULAR_LABELS = _TABULAR_SOURCE_LABELS | frozenset(
    re.sub(r"\s+", "", lab) for lab in _TABULAR_SOURCE_LABELS)
_TABULAR_FIELD_SPLIT = re.compile(r"[\t,;|]")
# A header FIELD is a short bare identifier: letters/digits/spaces/underscores/
# hyphens, at most three words. Quotes are stripped by the CSV parser, and a
# trailing `:`/`=` header suffix is removed, before this match -- so a code
# line's brackets, operators, quotes mid-field or `key: value` pairs, and a
# prose phrase longer than three words, never qualify.
_HEADER_FIELD_RE = re.compile(r"[^\W\d_][\w ,;-]*", re.UNICODE)
_HEADER_MAX_WORDS = 3


def _norm_header_field(field):
    """Normalize one delimited field for tabular label comparison: strip
    quotes and surrounding space, drop a trailing `:`/`=` (the
    `Patient Name:` / `Patient Name=` header spellings), fold underscores to
    spaces and collapse internal whitespace."""
    f = field.strip().strip('"').strip("'").strip()
    f = f.rstrip(":=").strip()
    return re.sub(r"[\s_]+", " ", f).strip().lower()


def _header_field(field):
    """One delimited header field as a normalized label, or None when the
    field is not a short bare header token: Unicode letters/digits/spaces/
    underscores/hyphens, at most _HEADER_MAX_WORDS words, optional trailing
    `:`/`=`. Anything carrying an operator, bracket, colon-with-content, `#`
    or other code punctuation is NOT a header field, and neither is prose."""
    f = field.strip()
    # One layer of quotes may remain when the line had no delimiter to parse
    # (a single quoted column); csv already unquotes parsed fields.
    if len(f) >= 2 and f[0] == f[-1] and f[0] in "\"'":
        f = f[1:-1].strip()
    f = f.rstrip(":= ").strip()
    if not _HEADER_FIELD_RE.fullmatch(f):
        return None
    if len(f.split()) > _HEADER_MAX_WORDS:
        return None
    return _norm_header_field(f)


_TABULAR_DELIMITERS = (",", "\t", ";", "|")


def _fields_under(line, delim):
    """csv fields of one line under a SPECIFIC delimiter (quoted fields are
    honoured, so a delimiter inside quotes never fragments the row)."""
    if delim not in line:
        return [line]
    try:
        return next(csv.reader([line], delimiter=delim, quotechar='"'))
    except (csv.Error, StopIteration):
        return [line]


def _parse_delimited_line(line):
    """Best-effort CSV field list for one line: the widest parse over every
    candidate delimiter. Used by diagnostics; header/data pairing uses
    _fields_under with a SINGLE delimiter so both rows agree."""
    best = [line]
    for delim in _TABULAR_DELIMITERS:
        fields = _fields_under(line, delim)
        if len(fields) > len(best):
            best = fields
    return best


def _header_shape(line):
    """(delimiter, normalized fields, width) when the line is a pure header
    row under SOME single delimiter -- every field a short bare header token
    -- else (None, None, 0)."""
    for delim in _TABULAR_DELIMITERS:
        if delim not in line:
            continue
        fields = [f for f in _fields_under(line, delim) if f.strip()]
        if len(fields) < 2:
            continue
        normalized = [_header_field(f) for f in fields]
        if any(n is None for n in normalized):
            continue
        return delim, normalized, len(fields)
    return None, None, 0


def _is_data_value(field):
    """A field carrying a VALUE rather than another column name: it contains a
    digit, or it is not a bare header token (punctuation, symbols, spaces)."""
    f = field.strip()
    if len(f) >= 2 and f[0] == f[-1] and f[0] in "\"'":
        f = f[1:-1].strip()
    if re.search(r"\d", f):
        return True
    return not _HEADER_FIELD_RE.fullmatch(f)


def tabular_patient_header(text):
    """True when the text contains a patient/credential EXPORT: a header row
    that names a sensitive column AND a data row under it.

    Structural evidence, never a bare keyword match:
    * the line starts at column 0 (an INDENTED line is code) and a leading BOM
      is ignored;
    * it parses under ONE delimiter into >= 2 fields, every one of which is a
      short bare header token (<= 3 words), so prose and code never qualify;
    * at least one field is EXACTLY a patient/credential label;
    * a following line, within the next few non-empty lines and under the SAME
      delimiter, has the SAME width and at least one data value (a digit or a
      non-token field). A bare header with no data row is column names, not
      patient data -- the real hooks/phi_scan.py agrees (it requires an SSN or
      email alongside a header), and requiring data removes the false
      positives on prose and code lists.

    A line that is ENTIRELY one bare label (``patient_name``, ``"access_token"``)
    is a one-column export header and refuses on its own."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.strip() or line[:1].isspace():
            continue
        stripped = line.lstrip("\ufeff")
        core = stripped.rstrip(",;\t| ").strip()
        if not any(d in core for d in _TABULAR_DELIMITERS):
            if _header_field(core) in TABULAR_LABELS:
                return True
        # A line that continues a CODE construct (its previous non-empty line
        # ends with a bracket, comma, '=', ';', ':' or backslash) is a list
        # element or an argument list, never a header row.
        prev = ""
        for back in range(i - 1, -1, -1):
            if lines[back].strip():
                prev = lines[back].rstrip()
                break
        if prev.endswith(("[", "(", ",", "=", ";", ":", "\\")):
            continue
        delim, normalized, width = _header_shape(stripped)
        if delim is None or not (set(normalized) & TABULAR_LABELS):
            continue
        labels = set(normalized) & TABULAR_LABELS
        # Two or more sensitive column names are an export header on their own.
        if len(labels) >= 2:
            return True
        for nxt in lines[i + 1:i + 6]:
            if not nxt.strip():
                continue
            raw = nxt.lstrip("\ufeff").strip()
            fields = [f for f in _fields_under(raw, delim) if f.strip()]
            if len(fields) != width:
                continue
            # One sensitive column name needs a data VALUE under it.
            if any(_is_data_value(f) for f in fields):
                return True
            break
    return False


# C2 (round J): patient-identity and credential-token KEY spellings the
# first shape layer missed. The underscore forms `patient_name:`,
# `date_of_birth:`, `medical_record_number:`, `patient_id:` and the
# JSON-quoted forms `"patient_name": ...` evaded PATIENT_HEADER (its word
# gaps bridge with `\s*`, never `_`, and the key's closing quote sat
# between the key and the `:` the pattern required); `client_secret:`
# evaded CREDS (there is no word boundary before `secret` inside the
# identifier), and `refresh_token:` / `oauth_token:` / short-valued
# `access_token:` were no CREDS keys at all. Both families are matched in
# EVERY spelling — bare (`date of birth: v`), underscore
# (`date_of_birth: v`), camel-case (`dateOfBirth: v`) and JSON-quoted
# (`"date_of_birth": "v"`) — by folding the word gaps to `[\s_-]*` around
# an optional closing quote, case-insensitively, with a `:`/`=` value. The
# leading `\b` keeps the key a whole identifier, and the `[:=]` value
# anchor keeps prose that merely mentions the term clean.
def _key_value_pattern(*words):
    return re.compile(
        r"(?i)\b[\"']?" + r"[\s_-]*".join(words)
        + r"[\"']?\s*[:=]\s*\S")


PATIENT_IDENTITY_KEYS = [
    _key_value_pattern("patient", "name"),
    _key_value_pattern("patient", "id"),
    _key_value_pattern("patient", "ssn"),
    _key_value_pattern("date", "of", "birth"),
    _key_value_pattern("medical", "record", "number"),
    _key_value_pattern("medical", "record", "no"),
    _key_value_pattern("medical", "record", "nbr"),
]
# C4 (wave 8): authToken / id_token join the credential-token keys —
# unambiguous OAuth/OIDC credential identifiers, so they get the FULL
# spelling treatment (bare / underscore / camel-case / JSON-quoted, with a
# `:`/`=` value) exactly like client_secret & co. The GENERIC word `token`
# is different: it is an ordinary variable name in packet code
# (`token = get_token()`) and a common prose word ("next token: 42"), so it
# is refused ONLY in its JSON credential-file spelling — a QUOTED key
# carrying a value (`"token": "..."`, `'token': ...`, any case) — never as
# a bare identifier or assignment.
GENERIC_TOKEN_KEY = re.compile(r"(?i)[\"']token[\"']\s*[:=]\s*\S")
CREDENTIAL_TOKEN_KEYS = [
    _key_value_pattern("client", "secret"),
    _key_value_pattern("refresh", "token"),
    _key_value_pattern("oauth", "token"),
    _key_value_pattern("access", "token"),
    _key_value_pattern("auth", "token"),
    _key_value_pattern("id", "token"),
    GENERIC_TOKEN_KEY,
]
# C4 (wave 8): SSN digit SHAPES the real hooks/phi_scan.py regex misses —
# it only matches the dashed `\d{3}-\d{2}-\d{4}` form, so nine CONTIGUOUS
# digits (`987654321`) and SPACE-separated 3-2-4 groups (`987 65 4321`)
# sailed through both the scanner and the shape layer. Both refuse as
# SSN_SHAPED_VALUE in packet files AND the brief. The boundaries are
# deliberately tight so ordinary numeric constants stay clean: the run
# must not touch another letter, digit or underscore on either side (so a
# 10-digit phone, a 13-digit ns timestamp, a hex/base64 literal, an
# identifier or a hash never contains a matchable run), and a decimal
# fraction is excluded on either side (`123456789.5`, `1.234567891`), so
# only a standalone nine-digit integer-shaped run refuses. There is no
# area/group filtering: the contract's own example (987654321) sits in the
# 900-range area, so EVERY standalone nine-digit run refuses.
SSN_CONTIGUOUS = re.compile(
    r"(?<![0-9A-Za-z_])(?<!\d\.)\d{9}(?![0-9A-Za-z_])(?!\.\d)")
SSN_SPACED = re.compile(
    r"(?<![0-9A-Za-z_])(?<!\d\.)\d{3}[ \t]\d{2}[ \t]\d{4}"
    r"(?![0-9A-Za-z_])(?!\.\d)")


# Order matters: CREDS stays FIRST so the round-E reasons (and their
# selftests) keep their exact reason codes; more specific shapes (JWT) come
# before the generic Bearer catch-all; the C2 (round-J) key categories come
# AFTER PATIENT_RECORD_HEADER and CREDS so every previously-covered shape
# keeps its stable reason (value-bearing `Patient Name: v` stays
# PATIENT_RECORD_HEADER, long/quoted `access_token:` stays
# CREDENTIAL_SHAPED_LITERAL, camel `patientName:` stays
# PATIENT_RECORD_HEADER) and only the previously-EVADING spellings report
# the new codes; the C4 (wave-8) SSN digit shapes come after the key
# categories so a patient/credential key CARRYING a nine-digit value
# (`patient_ssn: 987654321`) keeps its key reason; the tabular check comes
# LAST so a value-bearing patient header keeps its PATIENT_RECORD_HEADER
# reason and a bare CSV/TSV header row reports TABULAR_PATIENT_HEADER.
SHAPE_CATEGORIES = (
    ("CREDENTIAL_SHAPED_LITERAL", CREDS),
    ("PRIVATE_KEY_PEM_BLOCK", [PEM_PRIVATE_KEY]),
    ("JWT_BEARER_TOKEN", [JWT_BEARER]),
    ("BEARER_TOKEN_LITERAL", [BEARER_TOKEN]),
    ("PATIENT_RECORD_HEADER", [PATIENT_HEADER]),
    ("PATIENT_IDENTITY_KEY", PATIENT_IDENTITY_KEYS),
    ("CREDENTIAL_TOKEN_KEY", CREDENTIAL_TOKEN_KEYS),
    ("SSN_SHAPED_VALUE", [SSN_CONTIGUOUS, SSN_SPACED]),
    ("TABULAR_PATIENT_HEADER", None),
)

# C13: out_dir must never land on a synced or otherwise forbidden root. Tokens
# are matched against os.path.normcase()-folded paths, which lowercases and
# converts '/' to '\\' on Windows, so both slash styles and any casing are
# caught with a single comparison.
OUT_DIR_DENY = ("onedrive", "sharepoint", "example-org",
                "example-repo", "example-finance-share", "example-live-output",
                "example-backups", "c:\\dev\\worktrees", "c:\\dev\\gitdirs")

def shape_hit(text):
    """First credential/patient-record shape hit in text, as a reason code
    (C7: PEM private keys, JWT Bearer headers, other Bearer token forms,
    patient-record headers; C6: bare tabular CSV/TSV patient-export header
    rows; C2 round J: patient-identity keys — patient_name /
    date_of_birth / medical_record_number / patient_id / patient_ssn — and
    credential-token keys — client_secret / refresh_token / oauth_token /
    access_token / authToken / id_token (every spelling) plus the generic
    JSON-quoted `token` key — CREDS first so round-E reasons are stable;
    C4 wave 8: SSN digit shapes — nine contiguous digits and
    space-separated 3-2-4 groups — as SSN_SHAPED_VALUE)."""
    for reason, patterns in SHAPE_CATEGORIES:
        if patterns is None:
            if tabular_patient_header(text):
                return reason
            continue
        if any(p.search(text) for p in patterns):
            return reason
    return None

def _windows_short_path(p):
    """8.3-short spelling of p on Windows, or None when unavailable (non-Windows,
    GetShortPathNameW failure, or a path with no short spelling)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, 1024)
        if 0 < n < 1024:
            return buf.value
    except Exception:
        return None
    return None
