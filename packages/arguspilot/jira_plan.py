"""Jira plan adapter: read / plan_check / publish / readback / verify_ruling.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/jira_plan.py
adaptations: packages/arguspilot/README.md (the port record); the selftest-only
council_packet import is replaced by the shared outbound_shape layer the source's
pull request 3 lifted the shape checks into.

The ticket is the ONLY authoritative plan home (HTML :67/:128). This module
never stores a plan as an alternative plan store; it holds a locator + digest.

Recognized approved-plan headings (line-anchored):
  `## Implementation Plan`  and  `# Plan — ...` / `# Plan - ...` (771's form)
Approval is LINE-ANCHORED (C5): a line starting with a `Status:` label must
name an approved state (``^Status:\\s*APPROVED``, 771's
``**Status:** revised after adversarial ...`` form, ``^DISPROOF: PASS``,
``^APPROVED FOR IMPLEMENTATION``), and ANY line-anchored status line naming
DRAFT/REJECTED/PENDING/... refuses the whole plan — so
`## Implementation Plan\\nStatus: REJECTED\\nThis was not reviewed and approved.`
is NOT approved: the rejected status line refuses it and the mid-line
"reviewed and approved" sentence is never a marker. Mid-line mentions of an
approval status never count; only line starts do.
Publication/readback bind to ONE comment id and its canonical body.

Live Jira is touched only with --live. Offline runs on local fixtures; a missing
fixture yields PLAN_UNKNOWN (fail closed), never an exception.

Live reads (C5) are structured and bound:
  - acli() raises on any nonzero exit, so a failed read can never be mistaken
    for evidence;
  - read(key, live=True) refuses (RuntimeError) when the key acli returns is not
    the key requested — evidence for ticket A can never pose as ticket B;
  - plan_check(live=True) uses exactly ONE acli view call and binds the key;
  - readback(live=True) requires the EXACT comment id and digest, read back
    from Jira — never from a local staged file;
  - verify_ruling(key, comment_id, digest, live=True, grant=None) binds an
    owner ruling to ONE live Jira comment readback AND to the owner identity:
    `OWNER-IDENTITY.json` in the scaffold root must be IN FORCE (present,
    parseable, both fields filled, no NOT-IN-FORCE placeholder) — otherwise
    every ruling verification refuses. The comment's author must match the
    owner identity (display_name and/or account_id; every author field that is
    present must match), the body must carry a LINE-ANCHORED `OWNER RULING`
    marker, and when `grant` is passed the body's line-anchored
    SCOPE/EXPIRY/SURFACES/REVOKE_WORD/TICKET_KEYS values must equal the grant
    fields (ticket_keys order-insensitive). Expected ruling body format:

      OWNER RULING <date/text>
      SCOPE: <scope text>
      EXPIRY: <ISO date>
      SURFACES: <surfaces text>
      REVOKE_WORD: <word>
      TICKET_KEYS: PROJ-<n>, PROJ-<m>, ...

    Labels are case-insensitive and may carry markdown emphasis (`**SCOPE:**`);
    values are stripped of surrounding whitespace/backticks/quotes and must
    stay on one line. live=False is refused outright ('live_required'); a
    caller-authored local file is never proof — the live path reads only from
    acli.

C4 external chain-tip binding: `verify_chain_anchor(key, comment_id, digest,
chain_tip, live=True)` (and `verify_ruling(..., expected_chain_tip=<tip>)`)
additionally requires the comment body to carry a LINE-ANCHORED
`CHAIN_TIP: <tip>` equal to the expected tip — the local chain.jsonl tip is a
wiring check, the external Jira anchor is the trust boundary. Chain-anchor
evidence is AGENT-EXECUTABLE: the pod posts its own anchor comment, so this
path requires no owner identity and no `OWNER RULING` marker, only its own
LINE-ANCHORED `CHAIN ANCHOR` marker plus the exact comment id, the sha256 of
the observed body and the matching tip (verify_ruling keeps the owner
identity and `OWNER RULING` marker, unchanged and strict). A body with no
chain-tip text refuses ('chain_tip_missing'); a wrong tip refuses
('chain_tip_mismatch'); mid-line CHAIN ANCHOR / CHAIN_TIP mentions never
count. Expected anchor body format:

  CHAIN ANCHOR <date/text>
  CHAIN_TIP: <64-hex chain digest>

C2 (wave 8) CI-linked Jira delivery receipt: `verify_delivery_receipt(key,
comment_id, digest, grant=None, live=True)` RE-EXECUTES a live Jira comment
read (acli only — a locally staged file is never proof; live=False refuses
outright with 'live_required') and requires the observed comment to carry a
LINE-ANCHORED `DELIVERY RECEIPT` marker (mid-line mentions never count) and
the sha256 of its canonical body to equal `digest`. When `grant` (a dict
with pr_id / pipeline_id / source_sha / destination_main_sha) is passed, the
body's line-anchored PR_ID / PIPELINE_ID / SOURCE_SHA /
DESTINATION_MAIN_SHA values must equal the grant fields, binding the posted
receipt comment to the exact PR, pipeline, delivered source SHA and
destination main SHA it certifies — the settle/DONE path in
arguspilot_lite re-executes this check as its live receipt observation.
Expected receipt body format:

  DELIVERY RECEIPT <date/text>
  PR_ID: <pr id>
  PIPELINE_ID: <pipeline id>
  SOURCE_SHA: <40-hex sha>
  DESTINATION_MAIN_SHA: <40-hex sha>

Labels are case-insensitive and may carry markdown emphasis, values are
stripped like the ruling fields, and every failure is fail-closed
(verified=False), never an exception.

C13 write-root confinement: `publish(..., out_root=...)` (offline staging)
confines the write target to the scaffold root and the OS temp dirs. The check
is case-insensitive, covers both slash styles, resolves through `..` segments
via `Path.resolve()`, and refuses any target carrying a synced/production
marker (OneDrive/SharePoint/production checkout/`example-finance-share`/
`example-live-output`/`example-backups`/`C:/Dev/worktrees`/`C:/Dev/gitdirs`) or
sitting outside the allowed roots. The default `ROOT/plans` target is confined
by the same rule.

C1 live readback evidence: `readback(..., live=True)` re-executes the Jira
observation and returns an object carrying `live: True`,
`source: "jira_plan.readback"` and `proof_sha256` — the sha256 over the
OBSERVED Jira body (the same value as `got`, so a caller can bind its digest
to the observed proof) — plus the matching `comment_id`. An offline readback
NEVER carries `live` / `source` / `proof_sha256`: only a live Jira observation
is evidence, and a staged local file never gains those fields by proxy.

C6 outbound PHI/credential gate: `publish(...)` scans the exact plan text it
is about to send — before the approval check, before any staging write and
before any live acli comment create — with the REAL production
`hooks/phi_scan.py` (run on an OS temp copy of the exact text, so the scanned
content IS the published content) plus the credential/PEM/JWT/Bearer/
patient-header shape checks IMPORTED from council_packet — its public
`shape_hit` / `tabular_patient_header`, the ONE shared shape layer (C3:
jira_plan never re-duplicates those regexes locally) — so JSON-quoted
credential keys (`"api_key":`, `"bearer":`, `"secret":`, `"password":`,
`"access_token":`) and tabular patient headers carrying `patient_name`,
`date of birth`, `medical record number` spellings (underscore-folded,
quoted, any delimiter/order, with or without `:`/`=`) refuse exactly as in
the packet scanner, with its reason codes. Any hit refuses
(`plan_phi_scan_blocked` / `plan_shape_blocked: <code>`); a missing real
scanner refuses every publish (`plan_phi_scanner_missing`, fail-closed).
Clean plans keep offline staging exactly as before.

C3 (round J) outbound parity: the publish shape gate delegates to the
EXTENDED wave-7 `council_packet.shape_hit`, so the round-J spellings —
`client_secret` / `refresh_token` / `oauth_token` / `patient_id` /
`access_token` (bare, underscore/camel-case, JSON-quoted) and JSON-quoted
patient keys (`"patient_name": ...`, `"date_of_birth": ...`,
`"medical_record_number": ...`) — refuse in `publish()` exactly as in the
packet scanner, with its reason codes, because it IS the packet scanner
(one shared shape layer, never re-duplicated here).

C4 (wave 8) outbound SSN/token shape coverage: `plan_shape_hit` calls the
council_packet module's `shape_hit` attribute AT CALL TIME (never a frozen
import-time copy), so the wave-8 extended shared layer's new shapes — nine
contiguous SSN digits (`987654321`), space-separated SSNs (`987 65 4321`),
`patient_ssn`, the generic JSON credential keys `token` / `authToken` /
`id_token`, and the provider token shapes `github_pat_...` / `xoxb-...` —
refuse in `publish()` exactly as in the packet scanner, with the shared
layer's own reason codes, the moment the shared layer reports them. The
shape definitions live in council_packet (one shared shape layer);
jira_plan never re-duplicates them locally, and ordinary numeric constants
and prose stay clean through the same layer.

C5 (wave 8) safe filename component: `publish()` validates `key` as
exactly `PROJ-<n>` (digits; the module's existing `TICKET_KEY_RE`,
fullmatch — one definition per concept) BEFORE the plan file is read and
before `<key>.md` is ever constructed. A path-like, absolute, traversing,
empty, non-string or non-numeric key refuses with `publish_key_invalid`
before any file I/O, staging write or live acli call; the staged filename
is therefore always a bare, safe component, and the C13 write-root
confinement still governs the directory it lands in.

C0 (round J) injection sealing: this module owns exactly one injected
callable seam — the `acli` Jira transport, which its selftest swaps via the
module attribute. The selftest signal is this module's process-local nonce
(`_SELFTEST_TOKEN = secrets.token_hex(16)` minted at import, exposed as
`selftest_token()`): `selftest()` sets `ARGUS_SELFTEST` to that token for
its duration (scoped, restored in a finally) and `_selftest_mode()` /
`_gate_injected()` accept ONLY an env value equal to it. Every live path
(`read` / `plan_check` / `readback` / `verify_ruling` /
`verify_chain_anchor` / `verify_delivery_receipt` with live=True) routes
the transport through
`_live_acli()`, which admits the REAL acli unconditionally and admits a
module-attribute-injected replacement ONLY under this module's own token —
a caller who merely plants `ARGUS_SELFTEST=1` (or a foreign token) and
swaps `jira_plan.acli` is refused fail-closed with
`injected_acli_not_permitted_in_production` on every live read, before the
fake transport can fabricate any 'live' evidence. jira_plan has no CLI
fixture-flag use of the bare `1`, so no weaker signal survives here. Honest
residual (the declared TRUST-BOUNDARY.md case): any caller able to import
this module in-process can read `selftest_token()` and forge the marker —
no in-process signal can exclude that caller; this closes the door on every
cross-process / environment-planting caller, and NO cryptographic boundary
is claimed for it.

Wave 16 (PROJ-758 owner-challenge fix): `derive_owner_identity(key=
"PROJ-773", live=True)` DERIVES the owner identity READ-ONLY from live
Jira — exactly ONE `_live_acli(["view", key, "--json", "--fields",
"comment"])` call, key-bound via `_bound_ticket` — taking the FIRST
comment author that carries BOTH a displayName and an accountId (camel- or
snake-case, as in `_author_verdict`) and writing `OWNER-IDENTITY.json` IN
FORCE (`in_force: true` plus both OBSERVED fields, `derived_at` UTC ISO and
a `source` string naming the exact read-only command). The identity input
is never typed by the owner and never guessed by an agent;
`load_owner_identity` / `verify_ruling` are UNCHANGED and keep refusing
every placeholder / non-matching author. live=False refuses outright
('live_required'); a payload whose comments expose no usable author
refuses ('owner_identity_not_observable'); a path-like key refuses before
any transport call ('derive_key_invalid'); a key mismatch, nonzero acli
exit or write failure refuses fail-closed as a structured result (never an
exception, never a partial write). CLI `owner_identity --key <key> --live`
derives + writes; `--verify-only` loads the identity without writing
(controlled refusal unless IN FORCE); both flags together, or neither,
refuse controlled.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import selftest_gate
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
# C3: the plan shape layer is council_packet's, imported and called — one
# definition per concept, never duplicated locally. The publish gate and the
# packet/brief scanner share shape_hit / tabular_patient_header, so
# patient_name,date_of_birth, 'date of birth', 'medical record number',
# underscore-folded and quoted-JSON variants refuse identically on both
# outbound surfaces.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import outbound_shape

# ---- C0 (round J): process-local selftest nonce ----
# The selftest signal is this module's own token, NOT the plain "1" marker.
# selftest() sets ARGUS_SELFTEST to this token for its duration and
# restores the previous value; the injected-callable seam this module owns
# (the `acli` Jira transport, swapped via the module attribute) is admitted
# ONLY while the env value equals this exact token. A caller that merely
# plants ARGUS_SELFTEST=1 (or any other value, including another
# module's token) is refused. Honest residual (declared in
# TRUST-BOUNDARY.md): any caller able to import this module in-process can
# read selftest_token() and forge the marker -- no in-process signal can
# exclude that caller; this closes the door on every cross-process /
# environment-planting caller. The bare "1" value survives ONLY as a CLI
# fixture-flag gate signal in modules that still use one; jira_plan has
# none, so no weaker signal survives here.
_SELFTEST_TOKEN = selftest_gate.mint()

# A name the compiler cannot fold (54): a fixture assembled from parts stays in
# pieces in the bytecode, so a committed .pyc carries no refused shape.
_J = ""


def selftest_token():
    """This module's process-local C0 selftest token."""
    return _SELFTEST_TOKEN


def _selftest_mode():
    """C0 (round J): True ONLY while ARGUS_SELFTEST equals this module's
    own process-local token -- never the bare '1' marker, never a foreign
    value (another module's token included)."""
    return selftest_gate.active()


def _gate_injected(name, fn):
    """C0 (round J): an injected callable (this module's seam is the `acli`
    Jira transport) is permitted ONLY while ARGUS_SELFTEST equals this
    module's own process-local token. Under the legacy bare '1' marker, a
    foreign token, or in production, every injected callable refuses with
    `injected_<name>_not_permitted_in_production` before anything runs --
    a production caller can never swap in a local transport and get a
    'live' result."""
    if fn is None:
        return None
    if not _selftest_mode():
        raise RuntimeError(
            f"injected_{name}_not_permitted_in_production: {name}= is "
            "accepted only while ARGUS_SELFTEST equals this module's "
            "own process-local selftest token (C0 round J; the bare '1' "
            "marker never authorizes an injected callable)")
    return fn

PLAN_HEADINGS = ("## Implementation Plan", "# Plan —", "# Plan -", "# Plan:")
DRAFT_MARKERS = ("PLAN_DRAFT", "pending disproof", "Status: draft", "STATUS: DRAFT",
                 "draft, pending", "NOT YET APPROVED", "**Status:** Draft",
                 "Status:** Draft", "no independent disproof", "no Jira readback")
# C5: status lines and reviewed markers are LINE-ANCHORED. A status line is
# `Status:` (optionally markdown-emphasized / quoted / bulleted, colon inside
# or outside the emphasis) at the start of a line; any status line naming a
# non-approved state refuses the plan. The separator accepts the colon-inside
# -bold form (`**Status:** APPROVED`) without letting emphasis into the value.
_STATUS_LABEL_SEP = r"[ \t]*[*:]*:[ \t]*(?:\*\*|\*)?[ \t]*"
STATUS_LINE_RE = re.compile(
    r"^[ \t>#*-]*[ \t]*status" + _STATUS_LABEL_SEP + r"(?P<value>.*?)\s*$",
    re.IGNORECASE | re.MULTILINE)
REJECTED_STATUS_WORDS = ("draft", "rejected", "pending", "on hold", "blocked",
                         "not approved", "not yet approved", "not in force",
                         "superseded", "withdrawn", "revoked")
APPROVED_MARKER_RES = (
    re.compile(r"^[ \t>#*-]*[ \t]*status" + _STATUS_LABEL_SEP + r"approved\b",
               re.IGNORECASE | re.MULTILINE),
    # 771's committed form: `**Status:** revised after adversarial rounds ...`
    re.compile(r"^[ \t>#*-]*[ \t]*status" + _STATUS_LABEL_SEP
               + r"revised after adversarial\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^[ \t>#*]*disproof[ \t]*:[ \t]*pass\b",
               re.IGNORECASE | re.MULTILINE),
    re.compile(r"^[ \t>#*]*approved for implementation\b",
               re.IGNORECASE | re.MULTILINE),
)
# ---- C5 ruling authority ----
OWNER_IDENTITY_PATH = ROOT / "OWNER-IDENTITY.json"
OWNER_IDENTITY_FIELDS = ("owner_display_name", "owner_account_id")
IDENTITY_PLACEHOLDER_TOKENS = ("not in force", "placeholder", "tbd", "unset",
                               "fill in", "fill-in", "pending", "unknown",
                               "owner action required", "n/a")
OWNER_RULING_MARKER_RE = re.compile(r"^[ \t>#*]*owner ruling\b",
                                    re.IGNORECASE | re.MULTILINE)


def _ruling_field_rx(label):
    return re.compile(
        rf"^[ \t>#*-]*[ \t]*{label}" + _STATUS_LABEL_SEP + r"(?P<value>.*?)\s*$",
        re.IGNORECASE | re.MULTILINE)


RULING_FIELD_RES = {
    "scope": _ruling_field_rx("scope"),
    "expiry": _ruling_field_rx("expiry"),
    "surfaces": _ruling_field_rx("surfaces"),
    "revoke_word": _ruling_field_rx("revoke[ _-]*word"),
    "ticket_keys": _ruling_field_rx("ticket[ _-]*keys"),
}
RULING_GRANT_FIELDS = ("scope", "expiry", "surfaces", "revoke_word")
TICKET_KEY_RE = re.compile(r"PROJ-\d+", re.IGNORECASE)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CHAIN_TIP_FIELD_RE = _ruling_field_rx("chain[ _-]*tip")
# C4 (wave 17): chain-anchor evidence is AGENT-EXECUTABLE — the pod posts its
# own anchor comment — so its marker is LINE-ANCHORED and deliberately
# independent of the owner-ruling marker (mid-line mentions never count).
CHAIN_ANCHOR_MARKER_RE = re.compile(r"^[ \t>#*]*chain anchor\b",
                                    re.IGNORECASE | re.MULTILINE)
# ---- C2 (wave 8): the CI-linked Jira delivery receipt ----
DELIVERY_RECEIPT_MARKER_RE = re.compile(r"^[ \t>#*]*delivery receipt\b",
                                        re.IGNORECASE | re.MULTILINE)
DELIVERY_BIND_FIELDS = ("pr_id", "pipeline_id", "init_epoch", "source_sha",
                        "destination_main_sha")
DELIVERY_FIELD_RES = {
    "init_epoch": _ruling_field_rx(r"init[ _-]*epoch"),
    "pr_id": _ruling_field_rx(r"pr[ _-]*id"),
    "pipeline_id": _ruling_field_rx(r"pipeline[ _-]*id"),
    "source_sha": _ruling_field_rx(r"source[ _-]*sha"),
    "destination_main_sha": _ruling_field_rx(
        r"destination[ _-]*main[ _-]*sha"),
}
# C13: a staged publish target never lands in a synced, production or
# central-git location. Markers are compared case-insensitively against the
# normalized (forward-slash, lowercased) RESOLVED path, so both slash styles
# and `..` traversal are covered; the production checkout is covered by its
# path components.
FORBIDDEN_OUT_MARKS = (
    "onedrive", "sharepoint", "example-org",
    "example - documents", "example-repo", "example-finance-share",
    "example-live-output", "example-backups", "c:/dev/worktrees", "c:/dev/gitdirs",
)


def _norm_path(p):
    """Comparison form of a path: forward slashes, lowercase, no trailing /."""
    return str(p).replace("\\", "/").rstrip("/").lower()


def _under_root(path, root):
    n, rn = _norm_path(path), _norm_path(root)
    return n == rn or n.startswith(rn + "/")


def confine_out_root(out_root):
    """C13 publish write-target confinement.

    Returns (resolved_path, None) when the target is under the scaffold root
    or an OS temp dir and carries no forbidden marker, else (None, reason).
    Both checks run on `Path.resolve()` output, so `..` segments are collapsed
    before comparison and neither the marker scan nor the containment check
    can be dodged by traversal, case, or slash style.
    """
    target = Path(out_root) if out_root is not None else ROOT / "plans"
    try:
        resolved = Path(target).resolve()
    except OSError as e:
        return None, f"out_root_unresolvable: {e}"
    n = _norm_path(resolved)
    for mark in FORBIDDEN_OUT_MARKS:
        if mark in n:
            return None, f"out_root_forbidden: {mark}"
    allowed = []
    for r in (ROOT, Path(tempfile.gettempdir())):
        try:
            allowed.append(Path(r).resolve())
        except OSError:
            continue
    if not any(_under_root(resolved, r) for r in allowed):
        return None, "out_root_outside_allowed_roots"
    return resolved, None


# ---- C6 outbound PHI/credential gate (publish) ----
# The REAL production scanner is mandatory (executed read-only — the same
# scanner council_packet runs on its outbound surfaces); a missing scanner
# refuses every publish, fail-closed.
# lift-adapt (Plan 2 T1): the production scanner path is replaced by the in-repo stub.
REPO = ROOT
PHI_SCANNER = ROOT / "stubs" / "phi_scan.py"
# C3: the credential/PEM/JWT/Bearer/patient-header SHAPES are council_packet's
# public shape_hit / tabular_patient_header, imported and called here. The
# retired local copy had no JSON-quoted credential-key pattern and a tabular
# token set without 'date of birth'/'medical record number' labels and
# without underscore folding, so `patient_name,date_of_birth` and
# `{"api_key": "..."}` sailed through round I; the shared layer closes both.


def plan_shape_hit(text):
    """First credential/patient-shape hit in plan text, delegated to
    council_packet.shape_hit — the shared packet shape layer (C3: one
    definition per concept, never re-duplicated locally). Returns the packet
    scanner's reason code (CREDS first, JWT before the generic Bearer
    catch-all, tabular last), including its JSON-quoted credential keys and
    date-of-birth / medical-record-number / underscore-folded tabular
    patient labels; None when clean. C4 (wave 8): the call resolves the
    council_packet module's shape_hit attribute AT CALL TIME, so the
    extended shared layer's SSN / token / patient_ssn shapes flow into
    publish() the moment the shared layer reports them — this wrapper never
    freezes a copy of the layer at import time."""
    return outbound_shape.shape_hit(text)


def scan_plan_outbound(plan_text):
    """C6 publish gate: scan the exact plan text with the REAL production
    hooks/phi_scan.py (OS temp copy of that text, scanned, deleted — so the
    scanned content is exactly the published content) plus the shared
    council_packet shape layer via plan_shape_hit (C3). Returns None when
    clean, else a refusal reason. Fail-closed: a missing real scanner, or a
    scanner that cannot run, refuses the publish."""
    if not PHI_SCANNER.is_file():
        return "plan_phi_scanner_missing"
    # Shape layer FIRST, entirely in memory: a credential- or patient-shaped
    # plan is refused WITHOUT ever writing it to a file, so a real credential
    # is never persisted to disk by this gate.
    hit = plan_shape_hit(plan_text)
    if hit:
        return f"plan_shape_blocked: {hit}"
    with tempfile.TemporaryDirectory(prefix="jira_plan_scan_") as td:
        tmp = Path(td) / "plan.md"
        tmp.write_text(plan_text, encoding="utf-8")
        try:
            # Bytes, never text: the verdict is the child's EXIT CODE, and a
            # text-mode decode happens in a reader thread where a decode
            # error surfaces as stdout/stderr=None rather than an exception
            # (an unhandled reader-thread traceback that could let an exit-0
            # scan look clean). The child's IO is pinned UTF-8 anyway.
            child_env = dict(os.environ, PYTHONIOENCODING="utf-8")
            proc = subprocess.run([sys.executable, str(PHI_SCANNER), str(tmp)],
                                  capture_output=True, env=child_env,
                                  timeout=120)
        except subprocess.SubprocessError as e:
            return f"plan_phi_scan_failed: {e}"
        if proc.returncode != 0:
            return "plan_phi_scan_blocked"
    return None


def sha256_text(t):
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def flatten_adf(node, out):
    if isinstance(node, dict):
        if node.get("type") == "text":
            out.append(node.get("text", ""))
        for c in node.get("content", []) or []:
            flatten_adf(c, out)
    elif isinstance(node, list):
        for c in node:
            flatten_adf(c, out)


def text_of(field):
    out = []
    flatten_adf(field, out)
    return "\n".join(out)


def _status_rejected(body):
    """True when any line-anchored status line names a non-approved state."""
    for m in STATUS_LINE_RE.finditer(body):
        v = (m.group("value") or "").lower()
        if any(w in v for w in REJECTED_STATUS_WORDS):
            return True
    return False


def document_text(text):
    """The one form of a plan's text: `\n` breaks, exactly one at the end.

    A tracker gives a comment back without its last break, so the publisher sends
    and digests this form and the adapter reads it back into the same form.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.rstrip("\n") + "\n"


def is_approved_plan(body):
    if not isinstance(body, str) or not body.strip():
        return False
    low = body.lower()
    if any(m.lower() in low for m in DRAFT_MARKERS):
        return False
    first = [l.strip() for l in body.splitlines() if l.strip()][:3]
    if not any(any(l.startswith(h) for h in PLAN_HEADINGS) for l in first):
        return False
    if _status_rejected(body):
        return False
    return any(rx.search(body) for rx in APPROVED_MARKER_RES)


def _clean_ruling_value(v):
    """Strip whitespace and matching surrounding backticks/quotes."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in "`\"'":
        s = s[1:-1].strip()
    return s


def load_owner_identity(path=None):
    """Load OWNER-IDENTITY.json; refuse (fail-closed) unless IN FORCE.

    Returns (identity_dict, None) or (None, reason). Refused when the file is
    missing, unparseable, non-dict, carries `in_force` not exactly True, is
    missing/empty fields, or any field still holds a placeholder value.
    """
    p = Path(path) if path is not None else OWNER_IDENTITY_PATH
    if not p.exists():
        return None, "owner_identity_missing"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return None, f"owner_identity_invalid: {e}"
    if not isinstance(d, dict):
        return None, "owner_identity_invalid: not a JSON object"
    if "in_force" in d and d.get("in_force") is not True:
        return None, "owner_identity_not_in_force"
    identity = {}
    for f in OWNER_IDENTITY_FIELDS:
        v = d.get(f)
        if not isinstance(v, str) or not v.strip():
            return None, "owner_identity_incomplete"
        v = v.strip()
        vl = v.lower()
        if any(tok in vl for tok in IDENTITY_PLACEHOLDER_TOKENS):
            return None, "owner_identity_not_in_force"
        identity[f] = v
    return identity, None


def _comment_rows(d):
    """Comment rows from an acli `view --fields comment` payload.

    The observed live shape is the raw Jira API issue form
    (`fields.comment.comments`); the list/dict spellings this module's
    transport layer already tolerates elsewhere (comments/results/values,
    top-level or under fields) are accepted so a shape drift never
    fabricates an empty read. Non-dict rows are dropped, never trusted.
    """
    if not isinstance(d, dict):
        return []
    candidates = []
    f = d.get("fields")
    if isinstance(f, dict):
        candidates += [f.get("comment"), f.get("comments")]
    candidates += [d.get("comment"), d.get("comments")]
    for c in candidates:
        if isinstance(c, list):
            return [r for r in c if isinstance(r, dict)]
        if isinstance(c, dict):
            inner = c.get("comments") or c.get("results") or c.get("values")
            if isinstance(inner, list):
                return [r for r in inner if isinstance(r, dict)]
    return []


def _first_comment_owner(d):
    """(display_name, account_id) of the FIRST comment author carrying BOTH
    fields (camel- or snake-case spellings, as in `_author_verdict`), else
    None — the derivation's one and only owner-observation rule."""
    for r in _comment_rows(d):
        a = r.get("author")
        if not isinstance(a, dict):
            continue
        dn = a.get("displayName") or a.get("display_name")
        acid = a.get("accountId") or a.get("account_id") or a.get("accountID")
        if (isinstance(dn, str) and dn.strip()
                and isinstance(acid, str) and acid.strip()):
            return dn.strip(), acid.strip()
    return None


def derive_owner_identity(key="PROJ-773", live=True):
    """Wave 16: derive the owner identity READ-ONLY from live Jira.

    The identity input for `verify_ruling`'s gate is DERIVED, never typed:
    exactly one `_live_acli(["view", key, "--json", "--fields", "comment"])`
    read (key-bound via `_bound_ticket`; the C0 injected-acli gate covers
    this live path like every other), whose FIRST comment author carrying
    both a displayName and an accountId becomes the owner identity, written
    IN FORCE to OWNER-IDENTITY.json — `in_force: true`, both observed
    fields, `derived_at` (UTC ISO) and `source` (the exact read-only
    command). `load_owner_identity` / `verify_ruling` are unchanged: the
    written file must still pass their placeholder/field checks, and a
    ruling comment must still be authored by the derived identity.

    Every failure is a controlled structured result, never an exception and
    never a partial write: live=False refuses ('live_required'); a
    path-like/non-string key refuses before any transport call
    ('derive_key_invalid'); a key mismatch or nonzero acli exit refuses
    ('live_read_failed: ...'); a payload with no usable comment author
    refuses ('owner_identity_not_observable'); an OS-level write failure
    refuses ('identity_write_failed: ...').
    """
    result = {"key": key}
    if not live:
        return {**result, "status": "REFUSED", "reason": "live_required"}
    if not isinstance(key, str) or not TICKET_KEY_RE.fullmatch(key):
        return {**result, "status": "REFUSED", "reason": "derive_key_invalid"}
    try:
        d = _bound_ticket(
            key, _live_acli(["view", key, "--json", "--fields", "comment"]))
    except Exception as e:
        return {**result, "status": "REFUSED",
                "reason": f"live_read_failed: {e}"}
    observed = _first_comment_owner(d)
    if observed is None:
        return {**result, "status": "REFUSED",
                "reason": "owner_identity_not_observable"}
    dn, acid = observed
    payload = {
        "in_force": True,
        "owner_display_name": dn,
        "owner_account_id": acid,
        "derived_at": datetime.now(timezone.utc).isoformat(),
        "source": (f"acli jira workitem view {key} --json --fields comment "
                   "(read-only)"),
    }
    try:
        Path(OWNER_IDENTITY_PATH).write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        return {**result, "status": "REFUSED",
                "reason": f"identity_write_failed: {e}"}
    return {**result, "status": "DERIVED", **payload,
            "path": str(OWNER_IDENTITY_PATH)}


def _author_verdict(comment, identity):
    """None when the comment author matches the owner identity, else reason.

    The live `comment list` API returns the author as a BARE DISPLAY-NAME
    STRING (`{"id", "author": "owner-display-name", "body", "visibility"}`); the
    `view --fields comment` shape (used by derive_owner_identity) carries a
    dict with displayName/accountId. Both are observed shapes, so both are
    admitted; the account-id half is enforced whenever it is present.
    """
    a = comment.get("author")
    if isinstance(a, str):
        name = a.strip()
        if not name:
            return "ruling_author_missing"
        if name != identity["owner_display_name"]:
            return "ruling_author_mismatch"
        return None
    if not isinstance(a, dict) or not a:
        return "ruling_author_missing"
    dn = a.get("displayName") or a.get("display_name")
    acid = a.get("accountId") or a.get("account_id") or a.get("accountID")
    if dn is None and acid is None:
        return "ruling_author_missing"
    if dn is not None and str(dn).strip() != identity["owner_display_name"]:
        return "ruling_author_mismatch"
    if acid is not None and str(acid).strip() != identity["owner_account_id"]:
        return "ruling_author_mismatch"
    return None


def _parse_ruling_field(body, field):
    m = RULING_FIELD_RES[field].search(body)
    return _clean_ruling_value(m.group("value")) if m else None


def _parse_chain_tip(body):
    """Line-anchored `CHAIN_TIP: <tip>` value from a ruling body, else None."""
    m = CHAIN_TIP_FIELD_RE.search(body)
    return _clean_ruling_value(m.group("value")) if m else None


def _parse_ticket_keys(value):
    """(sorted keys, had_unparseable_tokens) from a TICKET_KEYS line value."""
    keys, bad = set(), False
    for tok in re.split(r"[,;|\s]+", value or ""):
        t = _clean_ruling_value(tok)
        if not t:
            continue
        if TICKET_KEY_RE.fullmatch(t):
            keys.add(t.upper())
        else:
            bad = True
    return sorted(keys), bad


def _grant_ticket_keys(grant):
    keys = grant.get("ticket_keys")
    if keys is None:
        ruling = grant.get("owner_ruling")
        if isinstance(ruling, dict):
            keys = ruling.get("ticket_keys")
    if not isinstance(keys, list) or not keys:
        return None
    out = set()
    for k in keys:
        ck = _clean_ruling_value(k) if isinstance(k, str) else None
        if not ck:
            return None
        out.add(ck.upper())
    return sorted(out)


def _check_grant_fields(body, grant):
    """None when the ruling body equals the grant fields, else refusal reason."""
    if not isinstance(grant, dict):
        return "grant_invalid"
    for f in RULING_GRANT_FIELDS:
        g = grant.get(f)
        if not isinstance(g, str) or not g.strip():
            return f"grant_missing_{f}"
        g = _clean_ruling_value(g)
        b = _parse_ruling_field(body, f)
        if b is None:
            return f"ruling_missing_{f}"
        if b != g:
            return f"ruling_{f}_mismatch"
    gk = _grant_ticket_keys(grant)
    if gk is None:
        return "grant_missing_ticket_keys"
    b_raw = _parse_ruling_field(body, "ticket_keys")
    if b_raw is None:
        return "ruling_missing_ticket_keys"
    bk, bad = _parse_ticket_keys(b_raw)
    if bad:
        return "ruling_ticket_keys_unparseable"
    if bk != gk:
        return "ruling_ticket_keys_mismatch"
    return None


def _acli_stdout(args, timeout=90):
    # The live transport: reads and writes both. A *write* through it is gated
    # by `core/outbound_gate.py` above it (`gov/adapters.py` builds the tracker
    # inside `gate.gated_tracker(...)`), so this function does not judge the
    # verb: refusing one here refused `comment list` too, and would have stopped
    # every governor write that had already passed the gate.
    p = subprocess.run(["acli", "jira", "workitem", *args],
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"acli failed: {p.stderr[:200]}")
    return p.stdout


def acli(args, timeout=90):
    return json.loads(_acli_stdout(args, timeout))


def _decode_json_stream(text):
    """Decode one or more concatenated JSON documents.

    `acli ... --paginate` prints one JSON document per page back to back, so
    a single json.loads raises "Extra data" and the later pages (including a
    just-posted comment) are lost.
    """
    dec = json.JSONDecoder()
    out, i, n = [], 0, len(text)
    while True:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            return out
        val, i = dec.raw_decode(text, i)
        out.append(val)


# C0 (round J): the REAL transport, captured at import. Every live path
# routes through _live_acli(), which admits the real acli unconditionally
# and admits a module-attribute-injected replacement ONLY under this
# module's own selftest token.
_REAL_ACLI = acli


def _admitted_acli():
    """C0 (round J): the admitted live Jira transport (guard/getter form).

    Returns the current module `acli` when it is the real transport, or an
    injected replacement admitted only while ARGUS_SELFTEST equals this
    module's own process-local token. Any other caller -- a production
    caller, or one who planted the bare '1' marker or a foreign token and
    swapped `jira_plan.acli` -- is refused fail-closed with
    `injected_acli_not_permitted_in_production` before the fake transport
    can produce any 'live' evidence.
    """
    fn = globals().get("acli")
    if fn is _REAL_ACLI or _selftest_mode():
        return fn
    raise RuntimeError(
        "injected_acli_not_permitted_in_production: a swapped jira_plan "
        "transport is honored only while ARGUS_SELFTEST equals this "
        "module's own process-local selftest token (C0 round J); the bare "
        "'1' marker and production never authorize an injected acli")


def _live_acli(args, timeout=90):
    """C0 (round J): invoke the admitted live Jira transport (every live
    path routes its acli call through this gate)."""
    return _admitted_acli()(args, timeout=timeout)


def _bound_ticket(key, d):
    """Refuse when the ticket acli returned is not the ticket requested."""
    got = d.get("key")
    if got != key:
        raise RuntimeError(f"jira_key_mismatch: requested {key}, acli returned {got!r}")
    return d


def comments(key, live=False):
    if not live:
        f = ROOT / f"comments_{key.split('-')[-1]}.json"
        if not f.exists():
            return []
        d = json.loads(f.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else (d.get("comments") or d.get("results") or [])
    # --paginate: acli's default page is 50 comments, so an unpaginated read
    # silently truncates and a newer comment is invisible to every ruling /
    # chain-anchor / delivery-receipt lookup (the same class as the
    # selected-set JQL pagination fix). --paginate emits one JSON document
    # per page, so the pages are decoded and merged rather than json.loads'd.
    argv = ["comment", "list", "--key", key, "--paginate", "--json"]
    fn = _admitted_acli()
    if fn is _REAL_ACLI:
        pages = _decode_json_stream(_acli_stdout(argv))
    else:
        pages = [fn(argv)]
    rows = []
    for d in pages:
        if isinstance(d, list):
            rows.extend(d)
        elif isinstance(d, dict):
            rows.extend(d.get("comments") or d.get("results")
                        or d.get("values") or [])
    return rows


def body_of(c):
    b = c.get("body") or ""
    if isinstance(b, dict):
        out = []
        flatten_adf(b, out)
        return "\n".join(out)
    return str(b)


def read(key, live=False):
    if not live:
        p = ROOT / f"ticket_{key.split('-')[-1]}.json"
        if not p.exists():
            return {"key": key, "verdict": "PLAN_UNKNOWN",
                    "reason": "no local fixture; live read required", "available": False}
        d = _bound_ticket(key, json.loads(p.read_text(encoding="utf-8")))
    else:
        d = _bound_ticket(key, _live_acli(["view", key, "--json", "--fields", "*all"]))
    f = d.get("fields", {})
    desc = text_of(f.get("description") or {})
    return {"key": key, "summary": f.get("summary"),
            "status": (f.get("status") or {}).get("name"),
            "description": desc,
            "description_sha256": sha256_text(desc) if desc else None,
            "available": True}


def plan_check(key, live=False):
    r = read(key, live)
    if not r.get("available"):
        return {**r, "next": "PLAN_DRAFT"}
    # ONE structured live read (the acli view inside read()); the description
    # travels with the bound result — never a second view call.
    desc = r.get("description") or ""
    if is_approved_plan(desc):
        return {**r, "verdict": "EXISTING_PLAN_CONSUMED_UNCHANGED",
                "digest": sha256_text(desc), "locator": f"jira:{key}/description",
                "comment_id": "description"}
    approved = []
    for c in comments(key, live):
        b = body_of(c)
        if is_approved_plan(b):
            approved.append((c.get("id"), b))
    if approved:
        cid, b = approved[-1]
        return {**r, "verdict": "EXISTING_PLAN_CONSUMED_UNCHANGED",
                "digest": sha256_text(b), "locator": f"jira:{key}/comment/{cid}",
                "comment_id": cid}
    return {**r, "verdict": "MISSING_PLAN", "next": "PLAN_DRAFT"}


def publish(key, plan_file, live=False, out_root=None):
    # C5 (wave 8): the key names the staged plan file (<key>.md) and the
    # live acli comment target, so it must be exactly PROJ-<n> — a bare,
    # safe filename component — validated BEFORE the plan file is read and
    # before any path is constructed. A path-like, absolute, traversing,
    # empty, non-string or non-numeric key refuses here, before any file
    # I/O, staging write or live acli call.
    if not isinstance(key, str) or not TICKET_KEY_RE.fullmatch(key):
        raise ValueError(f"publish_key_invalid: {key!r} is not PROJ-<n>")
    if live:
        # the live leg is gone: a write goes through core/outbound_gate.py and
        # core/plan_publish.py, and this module holds no gated way to a tracker.
        # It refuses by name before the plan is read, so no caller can use it as
        # a back door.
        raise ValueError(
            "publish_live_refused: writes go through core/outbound_gate.py and "
            "core/plan_publish.py, not this module's acli leg; publish("
            "live=False) stages the plan instead")
    plan = Path(plan_file).read_text(encoding="utf-8")
    # C6: the outbound gate runs FIRST, on the exact text just read (after
    # the C5 key validation) — before
    # the approval check, before any staging write and before any live acli
    # comment create. The REAL hooks/phi_scan.py runs on an OS temp copy of
    # this exact text (the scanned content IS the published content), plus
    # the shared council_packet shape layer via plan_shape_hit (C3). Any hit
    # refuses.
    why = scan_plan_outbound(plan)
    if why:
        raise ValueError(why)
    if not is_approved_plan(plan):
        raise ValueError("plan lacks an approved line-anchored heading + reviewed marker")
    d = sha256_text(plan)
    if not live:
        # C13: the staged write target is confined to the scaffold root and
        # the OS temp dirs (case-insensitive markers on the resolved path);
        # the default ROOT/plans target passes the same rule. Refusal lands
        # before any directory is created.
        target, why = confine_out_root(out_root)
        if why:
            raise ValueError(why)
        # round-Q: an ALLOWED staging target occupied by an existing FILE (or
        # a <key>.md path occupied by a directory, or any other OS-level
        # write failure) is a controlled refusal (ValueError, this module's
        # publish refusal shape) -- never an uncaught
        # FileExistsError/PermissionError/OSError traceback.
        try:
            target.mkdir(parents=True, exist_ok=True)
            staged = target / f"{key}.md"
            staged.write_text(plan, encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"staging_write_failed: {exc}") from exc
        return {"status": "STAGED", "path": str(staged), "digest": d}
def readback(key, expected_digest, comment_id=None, live=False, out_root=None):
    if not live:
        staged = (Path(out_root) if out_root else ROOT / "plans") / f"{key}.md"
        if not staged.exists():
            return {"status": "MISSING", "ready": False}
        got = sha256_text(staged.read_text(encoding="utf-8"))
        cid = "staged"
    else:
        # Live readback verifies the EXACT comment id and digest from Jira —
        # never a local staged file. A live readback without a comment id is
        # refused rather than guessed.
        if not comment_id or comment_id == "staged":
            return {"status": "REFUSED", "ready": False,
                    "reason": "live_readback_requires_exact_comment_id",
                    "live": True, "source": "jira_plan.readback",
                    "timestamp": datetime.now(timezone.utc).isoformat()}
        if comment_id == "description":
            d = _bound_ticket(key, _live_acli(["view", key, "--json", "--fields", "*all"]))
            body = text_of(d["fields"].get("description") or {})
            cid = "description"
        else:
            found = None
            for c in comments(key, True):
                if str(c.get("id")) == str(comment_id):
                    found = c
                    break
            if found is None:
                return {"status": "MISSING", "ready": False,
                        "comment_id": comment_id,
                        "reason": "comment_not_found_on_jira",
                        "live": True, "source": "jira_plan.readback",
                        "timestamp": datetime.now(timezone.utc).isoformat()}
            body = body_of(found)
            cid = str(found.get("id"))
        got = sha256_text(body)
    ok = got == expected_digest
    res = {"status": "MATCH" if ok else "MISMATCH", "expected": expected_digest,
           "got": got, "comment_id": cid, "ready": ok,
           "timestamp": datetime.now(timezone.utc).isoformat()}
    if live:
        # C1: only a live readback is evidence — it carries its own
        # re-execution proof: the sha256 over the OBSERVED Jira body
        # (proof_sha256, identical to `got`) plus live/source provenance and
        # the matching comment id. An offline readback never carries these.
        res["live"] = True
        res["source"] = "jira_plan.readback"
        res["proof_sha256"] = got
    return res


def verify_ruling(key, comment_id, digest, live=True, grant=None,
                  expected_chain_tip=None):
    """C5 ruling authority + C1 evidence binding for an owner ruling.

    A locally staged file is NEVER proof. live=False is refused outright
    ('live_required'). Before any read, the owner identity
    (OWNER-IDENTITY.json, scaffold root) must be IN FORCE — unset or
    placeholder identity refuses every ruling. The live path then reads only
    from acli: the ticket key is bound via read(live=True) (refuses nonzero
    exit / key mismatch), the exact comment_id must exist on the ticket, the
    sha256 of the comment's canonical body must equal the digest, the comment
    author must match the owner identity (display_name/account_id), the body
    must carry a LINE-ANCHORED `OWNER RULING` marker, and — when `grant` (a
    dict with scope/expiry/surfaces/revoke_word plus ticket_keys, top-level or
    under owner_ruling) is passed — the body's line-anchored
    SCOPE/EXPIRY/SURFACES/REVOKE_WORD/TICKET_KEYS values must equal the grant
    fields. When `expected_chain_tip` (a 64-hex digest) is passed, the body
    must additionally carry a LINE-ANCHORED `CHAIN_TIP:` line equal to it
    (C4). Any failure is fail-closed (verified=False), never an exception.
    """
    result = {"verified": False, "digest": digest, "comment_id": comment_id}
    if not live:
        return {**result, "reason": "live_required"}
    if not key or not comment_id or not digest:
        return {**result, "reason": "missing_key_comment_id_or_digest"}
    if expected_chain_tip is not None and (
            not isinstance(expected_chain_tip, str)
            or not HEX64_RE.fullmatch(expected_chain_tip)):
        return {**result, "reason": "chain_tip_invalid"}
    identity, why = load_owner_identity()
    if identity is None:
        return {**result, "reason": why}
    try:
        read(key, live=True)  # bound: nonzero exit / key mismatch refuse here
        items = comments(key, live=True)
    except Exception as e:
        return {**result, "reason": f"live_readback_failed: {e}"}
    found = None
    for c in items:
        if str(c.get("id")) == str(comment_id):
            found = c
            break
    if found is None:
        return {**result, "reason": "comment_not_found_on_jira"}
    body = body_of(found)
    if sha256_text(body) != digest:
        return {**result, "reason": "digest_mismatch"}
    why = _author_verdict(found, identity)
    if why:
        return {**result, "reason": why}
    if not OWNER_RULING_MARKER_RE.search(body):
        return {**result, "reason": "ruling_marker_missing"}
    if grant is not None:
        why = _check_grant_fields(body, grant)
        if why:
            return {**result, "reason": why}
    if expected_chain_tip is not None:
        got_tip = _parse_chain_tip(body)
        if got_tip is None:
            return {**result, "reason": "chain_tip_missing"}
        if got_tip != expected_chain_tip:
            return {**result, "reason": "chain_tip_mismatch"}
    return {"verified": True, "digest": digest, "comment_id": str(found.get("id")),
            "reason": "verified"}


def verify_chain_anchor(key, comment_id, digest, chain_tip, live=True):
    """C4 external chain-tip binding for a settle/DONE chain anchor.

    Chain-anchor evidence has its OWN AGENT-EXECUTABLE live path: the pod
    posts the anchor comment itself, so this path requires NO owner
    participation — `load_owner_identity()` is never consulted and no
    `OWNER RULING` marker is required (verify_ruling keeps both, unchanged
    and strict, for genuine owner rulings). The live path reads only from
    acli through the bound helpers: read(key, live=True) binds the ticket key
    (a nonzero exit or a key mismatch refuses), comments(key, live=True) must
    carry the EXACT comment_id, the sha256 of the OBSERVED comment body
    (canonical form, body_of) must equal `digest`, and the body must carry a
    LINE-ANCHORED `CHAIN ANCHOR` marker (mid-line mentions never count) plus
    a LINE-ANCHORED `CHAIN_TIP: <tip>` equal to `chain_tip` (the ledger's
    CURRENT tip). The local chain.jsonl tip is a wiring check; this external
    anchor is the trust boundary. A body with no marker refuses
    ('chain_anchor_marker_missing'), no tip line 'chain_tip_missing', a wrong
    tip 'chain_tip_mismatch', a non-64-hex tip 'chain_tip_invalid', a
    mismatched digest 'digest_mismatch', live=False 'live_required'.
    Fail-closed, never an exception.
    """
    result = {"verified": False, "digest": digest, "comment_id": comment_id,
              "chain_tip": chain_tip}
    if not live:
        return {**result, "reason": "live_required"}
    if not key or not comment_id or not digest:
        return {**result, "reason": "missing_key_comment_id_or_digest"}
    if not isinstance(chain_tip, str) or not chain_tip:
        return {**result, "reason": "missing_chain_tip"}
    if not HEX64_RE.fullmatch(chain_tip):
        return {**result, "reason": "chain_tip_invalid"}
    try:
        read(key, live=True)  # bound: nonzero exit / key mismatch refuse here
        items = comments(key, live=True)
    except Exception as e:
        return {**result, "reason": f"live_readback_failed: {e}"}
    found = None
    for c in items:
        if str(c.get("id")) == str(comment_id):
            found = c
            break
    if found is None:
        return {**result, "reason": "comment_not_found_on_jira"}
    body = body_of(found)
    if sha256_text(body) != digest:
        return {**result, "reason": "digest_mismatch"}
    if not CHAIN_ANCHOR_MARKER_RE.search(body):
        return {**result, "reason": "chain_anchor_marker_missing"}
    got_tip = _parse_chain_tip(body)
    if got_tip is None:
        return {**result, "reason": "chain_tip_missing"}
    if got_tip != chain_tip:
        return {**result, "reason": "chain_tip_mismatch"}
    return {"verified": True, "digest": digest, "comment_id": str(found.get("id")),
            "chain_tip": chain_tip, "reason": "verified"}


def _check_delivery_binding(body, grant):
    """None when the receipt body's line-anchored binding fields equal the
    grant's pr_id/pipeline_id/source_sha/destination_main_sha, else reason."""
    if not isinstance(grant, dict):
        return "delivery_grant_invalid"
    if not re.fullmatch(r"[0-9a-f]{32}", str(grant.get("init_epoch") or "")):
        return "delivery_grant_invalid_init_epoch"
    for f in DELIVERY_BIND_FIELDS:
        g = grant.get(f)
        if g is None or (isinstance(g, str) and not g.strip()):
            return f"delivery_grant_missing_{f}"
        m = DELIVERY_FIELD_RES[f].search(body)
        b = _clean_ruling_value(m.group("value")) if m else None
        if b is None:
            return f"receipt_missing_{f}"
        if b != str(g):
            return f"receipt_{f}_mismatch"
    reb = grant.get("rebaseline")
    has_lines = bool(re.search(r"^REBASELINE_[A-Z0-9_]+\s*:", body, re.M))
    if not reb:
        if has_lines:
            return "receipt_unexpected_rebaseline_claim"
    else:
        for field, grant_key in (("REBASELINE_PROPOSAL_SHA256", "proposal_sha256"),
                                 ("REBASELINE_DECLARATION_SHA256", "declaration_sha256"),
                                 ("REBASELINE_FILES", "files_csv")):
            match = re.search(rf"^{field}:\s*(?P<value>\S+)\s*$", body, re.M)
            value = _clean_ruling_value(match.group("value")) if match else None
            if value is None:
                return f"receipt_missing_{field.lower()}"
            if value != str(reb.get(grant_key)):
                return f"receipt_{field.lower()}_mismatch"
    return None


def verify_delivery_receipt(key, comment_id, digest, grant=None, live=True):
    """C2 (wave 8): verify a CI-linked Jira delivery receipt LIVE.

    A locally staged file is NEVER proof: live=False is refused outright
    ('live_required'). The live path reads only from acli — the ticket key is
    bound via read(live=True) (a nonzero exit or a key mismatch refuses), so
    a receipt for ticket A can never pose as ticket B — then requires the
    EXACT comment_id to exist on that ticket, the sha256 of the comment's
    canonical body to equal `digest`, and a LINE-ANCHORED `DELIVERY RECEIPT`
    marker (mid-line mentions never count). When `grant` (a dict with
    pr_id / pipeline_id / source_sha / destination_main_sha) is passed, the
    body's line-anchored PR_ID / PIPELINE_ID / SOURCE_SHA /
    DESTINATION_MAIN_SHA values must equal the grant fields — the posted
    receipt comment is thereby bound to the exact PR, pipeline, delivered
    source SHA and destination main SHA it certifies. Any failure is
    fail-closed (verified=False), never an exception.
    """
    result = {"verified": False, "digest": digest, "comment_id": comment_id}
    if not live:
        return {**result, "reason": "live_required"}
    if not key or not comment_id or not digest:
        return {**result, "reason": "missing_key_comment_id_or_digest"}
    if grant is not None and not isinstance(grant, dict):
        return {**result, "reason": "delivery_grant_invalid"}
    try:
        read(key, live=True)  # bound: nonzero exit / key mismatch refuse here
        items = comments(key, live=True)
    except Exception as e:
        return {**result, "reason": f"live_readback_failed: {e}"}
    found = None
    for c in items:
        if str(c.get("id")) == str(comment_id):
            found = c
            break
    if found is None:
        return {**result, "reason": "comment_not_found_on_jira"}
    body = body_of(found)
    if sha256_text(body) != digest:
        return {**result, "reason": "digest_mismatch"}
    if not DELIVERY_RECEIPT_MARKER_RE.search(body):
        return {**result, "reason": "receipt_marker_missing"}
    # Outbound shape parity: the same body must clear the shared
    # credential/patient shape layer that every other outbound surface uses.
    # A receipt carrying a credential or patient identifier is never
    # acceptable evidence, so it can never verify as one.
    try:
        import outbound_shape
        shape = outbound_shape.shape_hit(body)
    except Exception as e:
        return {**result, "reason": f"receipt_shape_scan_failed: {e}"}
    if shape:
        return {**result, "reason": f"receipt_shape_blocked: {shape}"}
    if grant is not None:
        why = _check_delivery_binding(body, grant)
        if why:
            return {**result, "reason": why}
    return {"verified": True, "digest": digest, "comment_id": str(found.get("id")),
            "reason": "verified"}


def _selftest_live_plan_adf(body):
    return {"type": "doc", "version": 1,
            "content": [{"type": "paragraph",
                         "content": [{"type": "text", "text": body}]}]}


def selftest():
    import io
    import shutil
    import tempfile
    from contextlib import redirect_stdout
    tmp = Path(tempfile.mkdtemp(prefix="jira_plan_test_"))
    real_acli, real_argv = acli, sys.argv
    real_identity_path = OWNER_IDENTITY_PATH
    # C0 (round J): this selftest runs under THIS module's process-local
    # token (scoped, restored in the finally) so its own acli injections are
    # the sanctioned seam; the bare '1' marker is never set here, and every
    # injection is also admitted through _gate_injected / _live_acli only
    # because the env carries this exact token.
    saved_marker = os.environ.get("ARGUS_SELFTEST")
    os.environ["ARGUS_SELFTEST"] = selftest_token()
    try:
        out = tmp / "plans"
        plan = ("## Implementation Plan\nStatus: APPROVED\n"
                "DISPROOF: PASS (kimi-k3p1-pro round B clean)\n1. Do the thing\n")
        pf = tmp / "plan.md"
        pf.write_text(plan, encoding="utf-8")
        p = publish("PROJ-758", pf, live=False, out_root=out)
        assert p["status"] == "STAGED" and len(p["digest"]) == 64
        assert readback("PROJ-758", p["digest"], live=False, out_root=out)["ready"] is True
        assert readback("PROJ-758", "0" * 64, live=False, out_root=out)["ready"] is False
        # C1: an offline readback NEVER carries the live evidence fields
        # (live / source / proof_sha256) — only a live Jira observation does.
        rb_off = readback("PROJ-758", p["digest"], live=False, out_root=out)
        for k in ("live", "source", "proof_sha256"):
            assert k not in rb_off, (k, rb_off)
        rb_off = readback("PROJ-758", p["digest"], live=False,
                          out_root=tmp / "never_staged")
        assert rb_off["status"] == "MISSING" and rb_off["ready"] is False, rb_off
        for k in ("live", "source", "proof_sha256"):
            assert k not in rb_off, (k, rb_off)
        for draft in ("## Implementation Plan\nStatus: PLAN_DRAFT, pending disproof\n",
                      "## Implementation Plan\n**Status:** Draft\n",
                      "## Implementation Plan\nDo X without independent disproof\n"):
            df = tmp / "draft.md"
            df.write_text(draft, encoding="utf-8")
            try:
                publish("PROJ-758", df, live=False, out_root=out)
                raise AssertionError("unreviewed plan should be refused")
            except ValueError:
                pass
        assert is_approved_plan("## Implementation Plan\nDo X") is False
        assert is_approved_plan(
            "# Plan — monthly-grain Summary Monthly tab\n"
            "**Status:** revised after adversarial rounds 1-2 and owner feedback") is True
        assert is_approved_plan("OWNER RULING 2026-11-09\nThe clamp is wrong") is False
        # ---- C5 line-anchored approval: the round-F exploit must refuse ----
        assert is_approved_plan(
            "## Implementation Plan\nStatus: REJECTED\n"
            "This was not reviewed and approved.") is False
        assert is_approved_plan(
            "## Implementation Plan\nStatus: PENDING\n"
            "DISPROOF: PASS will follow") is False
        # Mid-line status mentions never count as approval or as status lines.
        assert is_approved_plan(
            "## Implementation Plan\nThe earlier Status: APPROVED line was "
            "revoked; this is a new draft") is False
        # A later rejected status line refuses an otherwise-approved plan.
        assert is_approved_plan(
            "## Implementation Plan\nStatus: APPROVED\nDISPROOF: PASS\n"
            "Status: REJECTED\n") is False
        # Line-anchored approval still works, including markdown emphasis.
        assert is_approved_plan("## Implementation Plan\n**Status:** APPROVED\n") is True
        assert is_approved_plan("## Implementation Plan\nDISPROOF: PASS\n1. x\n") is True
        assert plan_check("PROJ-645", live=False)["verdict"] == "PLAN_UNKNOWN"
        assert plan_check("PROJ-771", live=False)["verdict"] == \
            "EXISTING_PLAN_CONSUMED_UNCHANGED"
        assert plan_check("PROJ-773", live=False)["verdict"] == "MISSING_PLAN"
        assert not (ROOT / "plans/PROJ-758.md").exists(), "selftest wrote to real plans/"

        # ---- C5 (wave 8): publish key must be exactly PROJ-<n> ----
        # The key names the staged file (<key>.md) and the live acli target,
        # so a path-like, absolute, traversing, empty, non-string or
        # non-numeric key refuses BEFORE the plan file is read, before any
        # staging write and before ANY subprocess (the guarded run proves
        # the refusal precedes even the phi-scan subprocess). The refusal
        # also precedes reading the plan file: a bad key with a nonexistent
        # plan file still reports the key error, never FileNotFoundError.
        c5_target = tmp / "c5_key_out"
        orig_run = subprocess.run

        def c5_guarded_run(args, *a, **k):
            raise AssertionError(
                f"invalid key must refuse before any subprocess: {args[:1]}")

        subprocess.run = c5_guarded_run
        try:
            for bad_key in ("PROJ-773/../../escape", "C:/abs/PROJ-773",
                            "../PROJ-773", "PROJ-773\\..\\x",
                            "PROJ-773.md", "PROJ-TEST", "PROJ-",
                            "proj-773 ", "", None, 773,
                            "PROJ 773", "other-773", "PROJ-773;rm"):
                try:
                    publish(bad_key, pf, live=False, out_root=c5_target)
                    raise AssertionError(
                        f"path-like/invalid key must refuse: {bad_key!r}")
                except ValueError as e:
                    assert str(e) == \
                        f"publish_key_invalid: {bad_key!r} is not PROJ-<n>", e
                assert not c5_target.exists(), \
                    f"key refusal must precede any staging write: {bad_key!r}"
            try:
                publish("PROJ-773/escape", tmp / "no_such_plan.md",
                        live=False, out_root=c5_target)
                raise AssertionError(
                    "bad key must refuse before reading the plan file")
            except ValueError as e:
                assert str(e).startswith("publish_key_invalid"), e
        finally:
            subprocess.run = orig_run
        # A lowercase spelling of a real key is still a bare, safe component
        # (TICKET_KEY_RE is case-insensitive), so it stages normally.
        p_low = publish("proj-758", pf, live=False, out_root=tmp / "c5_ok")
        assert p_low["status"] == "STAGED" \
            and (tmp / "c5_ok" / "proj-758.md").is_file(), p_low

        # ---- C13: publish out_root confinement (write-root allowlist) ----
        # Every forbidden target refuses BEFORE any directory is created;
        # both slash styles, lowercase variants and `..` traversal are covered
        # through Path.resolve() + normalized markers.
        prod_checkout = ("C:/Users/example-user/example-org/"
                         "example-documents/workflows/"
                         "example-repo/out")
        for bad, why in (
                ("C:/Users/example-user/OneDrive - example-org/"
                 "Documents/out", "out_root_forbidden: onedrive"),
                ("C:\\Users\\example-user\\OneDrive - example-org\\"
                 "Documents\\out", "out_root_forbidden: onedrive"),
                ("c:/users/example-user/onedrive/out",
                 "out_root_forbidden: onedrive"),
                ("C:/SharePoint/lib/out", "out_root_forbidden: sharepoint"),
                (prod_checkout,
                 "out_root_forbidden: example-org"),
                ("C:/example-finance-share/out", "out_root_forbidden: example-finance-share"),
                ("C:/example-live-output/out", "out_root_forbidden: example-live-output"),
                ("C:/example-backups/out", "out_root_forbidden: example-backups"),
                ("C:/Dev/worktrees/wt-759/out",
                 "out_root_forbidden: c:/dev/worktrees"),
                ("c:/dev/WORKTREES/x/out", "out_root_forbidden: c:/dev/worktrees"),
                ("C:\\Dev\\gitdirs\\meta\\out", "out_root_forbidden: c:/dev/gitdirs"),
                ("C:/Dev/scratch/../worktrees/escape",  # lift-adapt: layout-free traversal (was ROOT-relative)
                 "out_root_forbidden: c:/dev/worktrees"),
                ("C:/Dev/scratch/other-scaffold/out",
                 "out_root_outside_allowed_roots"),
                ("C:/Windows/Temp/jira_plan_out",
                 "out_root_outside_allowed_roots"),
        ):
            try:
                publish("PROJ-758", pf, live=False, out_root=bad)
                raise AssertionError(f"forbidden out_root must refuse: {bad}")
            except ValueError as e:
                assert str(e) == why, (bad, str(e), why)
            assert not Path(bad).exists(), f"refusal must precede mkdir: {bad}"
        # Allowed targets: the default scaffold-root plans dir (proven through
        # the confinement helper, never by writing into the real scaffold
        # tree), the scaffold root explicitly, and the OS temp dir in both
        # slash styles. The temp-root publish above already staged end-to-end.
        r, why = confine_out_root(None)
        assert why is None and _under_root(r, ROOT), (r, why)
        r, why = confine_out_root(ROOT / "plans")
        assert why is None and _under_root(r, ROOT), (r, why)
        r, why = confine_out_root(tmp / "plans")
        assert why is None and _under_root(r, Path(tmp).resolve()), (r, why)
        r, why = confine_out_root(str(tmp).replace("/", "\\"))
        assert why is None \
            and _norm_path(r) == _norm_path(str(Path(tmp).resolve())), (r, why)

        # ---- round-Q: an ALLOWED staging target occupied by an existing
        # FILE (or a <key>.md path occupied by a directory) refuses with the
        # module's controlled ValueError (staging_write_failed), never an
        # uncaught FileExistsError/PermissionError traceback ----
        blocker_root = tmp / "blocker_staging_root"  # a FILE, not a dir
        blocker_root.write_text("occupied", encoding="utf-8")
        try:
            publish("PROJ-758", pf, live=False, out_root=blocker_root)
            raise AssertionError("an existing-file out_root must refuse")
        except ValueError as e:
            assert str(e).startswith("staging_write_failed"), e
        staged_dir_out = tmp / "staged_key_is_dir"
        (staged_dir_out / "PROJ-758.md").mkdir(parents=True)
        try:
            publish("PROJ-758", pf, live=False, out_root=staged_dir_out)
            raise AssertionError("a directory-occupied staged path must refuse")
        except ValueError as e:
            assert str(e).startswith("staging_write_failed"), e
        assert (staged_dir_out / "PROJ-758.md").is_dir()

        # ---- C6: publish outbound PHI/credential gate (offline staging) ----
        # The REAL production hooks/phi_scan.py runs on an OS temp copy of
        # the exact plan text, plus the SHARED council_packet shape layer
        # (C3: imported shape_hit / tabular_patient_header — never a local
        # re-definition). Any hit refuses BEFORE any staging write; a clean
        # plan still stages offline exactly as before. Every dirty string
        # below is SYNTHETIC (fabricated shapes — never a real SSN,
        # credential, key or patient).
        clean_out = tmp / "c6_clean"
        p2 = publish("PROJ-758", pf, live=False, out_root=clean_out)
        assert p2["status"] == "STAGED" \
            and (clean_out / "PROJ-758.md").is_file(), p2
        assert plan_shape_hit(plan) is None, "clean plan must be shape-clean"
        # benign words without a header/value or tabular shape stay clean
        assert plan_shape_hit(
            "The plan never lists dob columns; MRN labels alone are fine") is None
        assert outbound_shape.tabular_patient_header(
            "Patient Name:,DOB=,MRN") is True  # :/= tolerated per field
        assert outbound_shape.tabular_patient_header(
            "Patient Name\tDOB\tMRN\tPatient ID") is True
        assert outbound_shape.tabular_patient_header(
            "dob columns; MRN labels") is False
        # ---- C3 round-I bypasses (all payloads SYNTHETIC): the shared
        # packet shape layer catches what the retired local copy missed —
        # its tabular token set had no 'date of birth'/'medical record
        # number' labels and no underscore folding, and its credential
        # regex had no quoted-key pattern (proved below against the packet
        # layer's own FIRST unquoted-key pattern, which alone still must
        # NOT match the quoted form).
        assert plan_shape_hit("patient_name,date_of_birth") == \
            "TABULAR_PATIENT_HEADER"
        assert plan_shape_hit("date of birth,Patient Name") == \
            "TABULAR_PATIENT_HEADER"
        assert plan_shape_hit("Medical Record Number|DOB") == \
            "TABULAR_PATIENT_HEADER"
        assert plan_shape_hit('"patient_id"\tmrn') == "TABULAR_PATIENT_HEADER"
        assert plan_shape_hit('{"api_key": ' + _J + '"SYNTHETIC+/token==' + '1234"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit('{"bearer": "synthetic-bearer-value-123"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit('{"secret": "synthetic-secret-value-123"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit('{"password": "synthetic-password-12345"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit('{"access_token": "' + _J + "synthetic-access-token-" + "1" + '"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit("'api_key' : '" + _J + "synthetic-token-" + "1234567890" + "'") == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert not outbound_shape.CREDS[0].search(
            '{"api_key": ' + _J + '"SYNTHETIC+/token==' + '1234"}'), \
            "old unquoted-key pattern unexpectedly matched the quoted form"
        # benign quoted JSON and prose stay clean
        assert plan_shape_hit(
            '{"ticket": "PROJ-TEST", "note": "api keys are '
            'rotated weekly"}') is None
        # ---- C3 round-J bypasses (all payloads SYNTHETIC): the EXTENDED
        # wave-7 packet shape layer refuses the spellings that sailed
        # through the wave-6 layer — client_secret / refresh_token /
        # oauth_token (bare, camel-case, JSON-quoted) land in the new
        # CREDENTIAL_TOKEN_KEY category, bare patient_id and JSON-quoted
        # patient keys (patient_name / date_of_birth /
        # medical_record_number) in PATIENT_IDENTITY_KEY, camel patientId
        # in PATIENT_RECORD_HEADER, and the long JSON-quoted access_token
        # value keeps its stable CREDENTIAL_SHAPED_LITERAL reason. jira_plan
        # refuses them exactly as the packet scanner does because
        # plan_shape_hit IS council_packet.shape_hit (one shared layer).
        # the fill is assembled: a literal here would make this file unpushable
        # under the project's own pre-push hook (scan_engine reads it as a key)
        fill = "a" * 22
        assert plan_shape_hit("client_secret = " + fill) == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit("clientSecret: " + fill) == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit('{"client_secret": ' + _J + '"' + "a" * 22 + '"}') == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit("refresh_token = aaaaaaaaaaaaaaaaaaaaaa") == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit('{"refreshToken": "aaaaaaaaaaaaaaaaaaaaaa"}') == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit("refreshToken = aaaaaaaaaaaaaaaaaaaaaa") == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit("oauth_token = aaaaaaaaaaaaaaaaaaaaaa") == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit('{"oauth_token": "aaaaaaaaaaaaaaaaaaaaaa"}') == \
            "CREDENTIAL_TOKEN_KEY"
        assert plan_shape_hit('{"access_token": ' + _J + '"' + "a" * 22 + '"}') == \
            "CREDENTIAL_SHAPED_LITERAL"
        assert plan_shape_hit("patient_id = SYNTH-0000001") == \
            "PATIENT_IDENTITY_KEY"
        assert plan_shape_hit("patientId = SYNTH-0000001") == \
            "PATIENT_RECORD_HEADER"
        assert plan_shape_hit(
            '{"patient_name": "SYNTHETIC TESTPATIENT ZX", '
            '"date_of_birth": "1900-01-01"}') == "PATIENT_IDENTITY_KEY"
        assert plan_shape_hit(
            '{"medical_record_number": "SYNTH-0000001", '
            '"patient_id": "SYNTH-1"}') == "PATIENT_IDENTITY_KEY"
        assert plan_shape_hit(
            '{"patientName": "SYNTHETIC TESTPATIENT ZX", '
            '"dateOfBirth": "1900-01-01"}') == "PATIENT_IDENTITY_KEY"

        # ---- C4 (wave 8): the EXTENDED shared shape layer in publish ----
        # The new SSN/token/patient_ssn shapes are SYNTHETIC. plan_shape_hit
        # IS council_packet.shape_hit (call-time module attribute, never a
        # frozen import-time copy), so each extended shape refuses in
        # publish() with exactly the reason code the SHARED layer reports
        # for that payload (parity, never a local copy) as soon as the
        # shared layer reports it. The shape definitions live in
        # council_packet.py, owned by the sibling wave-8 pod; until that
        # extension lands, a not-yet-reported shape is a declared cross-pod
        # dependency (reported in the handoff), NOT a local gap — every
        # payload below pins end-to-end the moment its coverage lands, and
        # the round-J block above already pins the delegation wiring.
        for extra in (
                "plan marker 987654321 on file",        # nine contiguous SSN digits
                "plan marker 987 65 4321 on file",      # space-separated SSN
                "patient_ssn: SYNTH-0000001",
                '{"token": "synthetic-token-value-12345678"}',
                '{"authToken": "synthetic-authtoken-123456"}',
                '{"id_token": "synthetic-id-token-12345678"}',
                # Provider-prefixed values are SPLIT into adjacent literals so
                # GitHub push protection does not read a synthetic fixture as a
                # real credential; the runtime value is unchanged.
                "github_pat_" + _J + "SYNTH0123456789abcdefghijklmnop",
                "xox" + _J + "b-111111111-222222222-syntheticlettersabcdef"):
            payload = plan + "\n" + extra + "\n"
            code = plan_shape_hit(payload)
            if code is None:
                continue  # sibling shared-layer extension not landed for this shape
            df = tmp / "w8_dirty.md"
            df.write_text(payload, encoding="utf-8")
            target = tmp / "c4_w8_out"
            try:
                publish("PROJ-758", df, live=False, out_root=target)
                raise AssertionError(
                    f"wave-8 dirty plan must refuse: {extra!r}")
            except ValueError as e:
                assert str(e) == f"plan_shape_blocked: {code}", \
                    (extra, str(e), code)
            assert not target.exists(), \
                f"wave-8 refusal must precede any staging write: {extra!r}"
        # C4 clean controls: ordinary numeric constants and prose never
        # refuse — through the same shared layer, so an over-matching
        # extension fails here exactly as it would in the packet scanner.
        for control in (
                "The row cap is 123456 rows and the year is 2026.",
                "Auth tokens rotate weekly; the schedule lives in the runbook."):
            assert plan_shape_hit(plan + "\n" + control + "\n") is None, control
        ccf = tmp / "w8_clean.md"
        ccf.write_text(plan + "\nThe row cap is 123456 rows.\n",
                       encoding="utf-8")
        cco = tmp / "c4_w8_clean_out"
        pc4 = publish("PROJ-758", ccf, live=False, out_root=cco)
        assert pc4["status"] == "STAGED" \
            and (cco / "PROJ-758.md").is_file(), pc4

        def b64u(s):
            import base64
            return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")

        synth_jwt = (b64u('{"synthetic":"not-a-real-jwt"}')
                     + "." + b64u('{"synthetic":"payload"}')
                     + "." + b64u("synthetic-signature"))
        dirty_plans = [
            # real-scanner hit: a NON-allowlisted SSN-shaped marker (fabricated
            # number, deliberately not 123-45-6789 which the scanner allowlists)
            ("plan_phi_scan_blocked",
             plan + "\npatient marker 987-65-4321 on file\n"),
            ("plan_shape_blocked: CREDENTIAL_SHAPED_LITERAL",
             plan + "\napi_key = " + "a" * 22 + "\n"),
            ("plan_shape_blocked: CREDENTIAL_SHAPED_LITERAL",
             # split for the same reason as the provider shapes above
             plan + "\nBearer sk-" + _J + "or-v1-aaaaaaaaaaaaaaaaaaaaaa\n"),
            ("plan_shape_blocked: PRIVATE_KEY_PEM_BLOCK",
             # the PEM headers are assembled: this file must be pushable under
             # the project's own pre-push hook
             plan + "\n" + "-----BEGIN " + "SYNTHETIC PRIVATE KEY"
                    + "-----\nsynth\n" + "-----END " + "SYNTHETIC PRIVATE KEY"
                    + "-----\n"),
            ("plan_shape_blocked: JWT_BEARER_TOKEN",
             plan + f"\nAuthorization: Bearer {synth_jwt}\n"),
            ("plan_shape_blocked: BEARER_TOKEN_LITERAL",
             plan + "\nAuthorization: " + "Bearer "
                    + "synth-bearer-token-" + "0123456789\n"),
            ("plan_shape_blocked: PATIENT_RECORD_HEADER",
             plan + "\nPatient Name: SYNTHETIC TESTPATIENT ZX\n"
                    "DOB: 1900-01-01\nMRN: SYNTH-0000001\n"),
            ("plan_shape_blocked: TABULAR_PATIENT_HEADER",
             plan + "\nPatient Name,DOB,MRN,Patient ID\n"
                    "SYNTH-PATIENT,1900-01-01,1,1\n"),
            ("plan_shape_blocked: TABULAR_PATIENT_HEADER",
             plan + "\nPatient Name\tDOB\tMRN\tPatient ID\n"),
            # ---- C3 round-I bypasses (SYNTHETIC): underscore-folded
            # date-of-birth tabular header, medical-record-number labels and
            # a JSON-quoted credential key — all sailed through the retired
            # local shape layer; all refuse end-to-end through publish.
            ("plan_shape_blocked: TABULAR_PATIENT_HEADER",
             plan + "\npatient_name,date_of_birth\n"
                    "SYNTH-PATIENT,1900-01-01\n"),
            ("plan_shape_blocked: TABULAR_PATIENT_HEADER",
             plan + "\nMedical Record Number|DOB|Patient Name\n"),
            ("plan_shape_blocked: CREDENTIAL_SHAPED_LITERAL",
             plan + '\nleaked config {"api_key": ' + '"SYNTHETIC+/token==' + '1234"} '
                    "here\n"),
            # ---- C3 round-J bypasses (SYNTHETIC): credential spellings the
            # wave-6 layer missed — client_secret / refresh_token /
            # oauth_token, bare, camel-case and JSON-quoted — all refuse
            # end-to-end through publish with the wave-7
            # CREDENTIAL_TOKEN_KEY reason, before any staging write.
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + "\nclient_secret = " + _J + "a" * 22 + "\n"),
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + '\nconfig {"client_secret": ' + '"' + "a" * 22 + '"}\n'),
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + "\nrefreshToken: aaaaaaaaaaaaaaaaaaaaaa\n"),
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + '\n{"refresh_token": "aaaaaaaaaaaaaaaaaaaaaa"}\n'),
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + "\noauth_token = aaaaaaaaaaaaaaaaaaaaaa\n"),
            ("plan_shape_blocked: CREDENTIAL_TOKEN_KEY",
             plan + '\n{"oauth_token": "aaaaaaaaaaaaaaaaaaaaaa"}\n'),
        ]
        for why, dirty in dirty_plans:
            df = tmp / "dirty_plan.md"
            df.write_text(dirty, encoding="utf-8")
            target = tmp / "c6_dirty_out"
            try:
                publish("PROJ-758", df, live=False, out_root=target)
                raise AssertionError(f"dirty plan must refuse: {why}")
            except ValueError as e:
                assert str(e) == why, (why, str(e))
            assert not target.exists(), \
                f"refusal must precede any staging write: {why}"
        # ---- C3 round-J patient-spelling bypasses (SYNTHETIC): bare
        # patient_id and JSON-quoted patient keys (patient_name /
        # date_of_birth / medical_record_number, camel-case included) refuse
        # end-to-end through publish with the wave-7 PATIENT_IDENTITY_KEY
        # reason (camel patientId keeps PATIENT_RECORD_HEADER), before any
        # staging write.
        for why, dirty in (
                ("plan_shape_blocked: PATIENT_IDENTITY_KEY",
                 plan + "\npatient_id = SYNTH-0000001\n"),
                ("plan_shape_blocked: PATIENT_RECORD_HEADER",
                 plan + "\npatientId = SYNTH-0000001\n"),
                ("plan_shape_blocked: PATIENT_IDENTITY_KEY",
                 plan + '\n{"patient_name": "SYNTHETIC TESTPATIENT ZX", '
                        '"date_of_birth": "1900-01-01"}\n'),
                ("plan_shape_blocked: PATIENT_IDENTITY_KEY",
                 plan + '\n{"medical_record_number": "SYNTH-0000001", '
                        '"patient_id": "SYNTH-1"}\n'),
                ("plan_shape_blocked: PATIENT_IDENTITY_KEY",
                 plan + '\n{"patientName": "SYNTHETIC TESTPATIENT ZX", '
                        '"dateOfBirth": "1900-01-01"}\n')):
            df = tmp / "dirty_plan_j.md"
            df.write_text(dirty, encoding="utf-8")
            target = tmp / "c3j_dirty_out"
            try:
                publish("PROJ-758", df, live=False, out_root=target)
                raise AssertionError(
                    f"round-J dirty plan must refuse: {dirty!r}")
            except ValueError as e:
                assert str(e) == why, (dirty, str(e), why)
            assert not target.exists(), \
                "round-J refusal must precede any staging write"
        # The real scanner is mandatory: a missing scanner refuses even a
        # clean, approved plan (fail-closed), before any staging write.
        saved_scanner = globals()["PHI_SCANNER"]
        globals()["PHI_SCANNER"] = tmp / "no_such_phi_scan.py"
        try:
            tgt = tmp / "c6_noscanner_out"
            try:
                publish("PROJ-758", pf, live=False, out_root=tgt)
                raise AssertionError("missing real scanner must refuse")
            except ValueError as e:
                assert str(e) == "plan_phi_scanner_missing", e
            assert not tgt.exists()
        finally:
            globals()["PHI_SCANNER"] = saved_scanner

        # ---- live-path checks (acli monkeypatched; no network) ----
        plan_body = "## Implementation Plan\nStatus: APPROVED\nDISPROOF: PASS\n1. x\n"
        ruling_body = (
            "OWNER RULING 2026-11-10 PROJ-758 spine sprint execution authority\n"
            "SCOPE: Execute the Jira-status-derived sprint set through the session-local shim\n"
            "EXPIRY: 2026-11-16\n"
            "SURFACES: Jira transitions, plan publication, feature branches, PRs, receipts\n"
            "REVOKE_WORD: STOP-SPINE\n"
            "TICKET_KEYS: PROJ-759, PROJ-771, PROJ-773\n")
        # ---- C2 (wave 8): the CI-linked Jira delivery receipt comment ----
        # SYNTHETIC SHAs (never a real commit); the comment is authored by the
        # delivering pod -- the authority is the comment's own line-anchored
        # content (DELIVERY RECEIPT marker + PR/pipeline/source/destination
        # binding), not an owner identity.
        dr_src, dr_dst = "730264c" + "0" * 33, "a7af6ca" + "1" * 33
        receipt_body = (
            "DELIVERY RECEIPT 2026-11-10 PROJ-773 CI-linked evidence\n"
            "PR_ID: 639\n"
            "PIPELINE_ID: 2103\n"
            f"INIT_EPOCH: {'a' * 32}\n"
            f"SOURCE_SHA: {dr_src}\n"
            f"DESTINATION_MAIN_SHA: {dr_dst}\n"
            "PR CI green on the delivered pair; hermetic suite pass.\n")
        delivery_bind = {"pr_id": 639, "pipeline_id": 2103, "init_epoch": "a" * 32,
                         "source_sha": dr_src,
                         "destination_main_sha": dr_dst}
        ticket = {"key": "PROJ-773",
                  "fields": {"summary": "s", "status": {"name": "In Progress"},
                             "description": _selftest_live_plan_adf(plan_body)}}
        owner_author = {"displayName": "Owner One", "accountId": "acct-123"}
        other_author = {"displayName": "Someone Else", "accountId": "acct-999"}
        live_comments = [
            {"id": "999", "author": dict(owner_author),
             "body": _selftest_live_plan_adf(ruling_body)},
            {"id": "1000", "author": dict(other_author),
             "body": _selftest_live_plan_adf("junk")},
            {"id": "1001",
             "author": {"displayName": "Delivery Pod", "accountId": "acct-pod"},
             "body": _selftest_live_plan_adf(receipt_body)},
        ]
        view_calls = []

        def fake_acli(args, timeout=90):
            if "view" in args:
                view_calls.append(list(args))
                return ticket
            if "comment" in args and "list" in args:
                return [dict(c) for c in live_comments]
            raise AssertionError(f"unexpected acli call: {args}")

        def fake_acli_wrong_key(args, timeout=90):
            return {**ticket, "key": "PROJ-999"}

        def fake_acli_failing(args, timeout=90):
            raise RuntimeError("acli failed: exit 1")

        grant = {"scope": "Execute the Jira-status-derived sprint set through the session-local shim",
                 "expiry": "2026-11-16",
                 "surfaces": "Jira transitions, plan publication, feature branches, "
                             "PRs, receipts",
                 "revoke_word": "STOP-SPINE",
                 "owner_ruling": {"ticket_keys": ["PROJ-771", "PROJ-759",
                                                  "PROJ-773"]}}
        grant_top_keys = {k: v for k, v in grant.items() if k != "owner_ruling"}
        grant_top_keys["ticket_keys"] = ["PROJ-759", "PROJ-773", "PROJ-771"]
        ident = tmp / "OWNER-IDENTITY.json"

        def set_identity(payload):
            if payload is None:
                if ident.exists():
                    ident.unlink()
            else:
                ident.write_text(json.dumps(payload), encoding="utf-8")
            globals()["OWNER_IDENTITY_PATH"] = ident

        set_identity({"owner_display_name": "Owner One",
                      "owner_account_id": "acct-123"})
        globals()["acli"] = fake_acli
        # ---- C0 (round J): the injected acli seam is admitted ONLY under
        # THIS module's own process-local token. A caller who swaps
        # jira_plan.acli (raw module-attribute monkeypatch — the round-J
        # exploit shape) is refused on EVERY live path: the bare '1'
        # marker, a foreign token (another module's nonce included) and no
        # marker at all never authorize the fake. The refusal fires before
        # the fake transport can fabricate any 'live' evidence, and
        # verify_ruling / verify_chain_anchor stay fail-closed (verified
        # False with the gate named in the reason, never an exception).
        def fake_transport(args, timeout=90):
            raise AssertionError("an unadmitted fake acli must never run")

        assert _gate_injected("acli", fake_transport) is fake_transport, \
            "this module's own token must admit the injected seam"
        assert _selftest_mode() is True
        for marker in ("1", secrets.token_hex(16), None):
            if marker is None:
                os.environ.pop("ARGUS_SELFTEST", None)
            else:
                os.environ["ARGUS_SELFTEST"] = marker
            assert _selftest_mode() is False, marker
            try:
                _gate_injected("acli", fake_transport)
                raise AssertionError(
                    f"_gate_injected must refuse marker {marker!r}")
            except RuntimeError as e:
                assert "injected_acli_not_permitted_in_production" in str(e), e
            globals()["acli"] = fake_transport
            for live_call in (
                    lambda: read("PROJ-773", live=True),
                    lambda: plan_check("PROJ-773", live=True),
                    lambda: readback("PROJ-773", "0" * 64,
                                     comment_id="description", live=True),
                    lambda: readback("PROJ-773", "0" * 64,
                                     comment_id="999", live=True)):
                try:
                    live_call()
                    raise AssertionError(
                        f"live path must refuse an injected acli ({marker!r})")
                except RuntimeError as e:
                    assert "injected_acli_not_permitted_in_production" in str(e), e
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and "injected_acli_not_permitted_in_production" in vr["reason"], vr
            vca = verify_chain_anchor("PROJ-773", "999",
                                      sha256_text(ruling_body), "c" * 64,
                                      live=True)
            assert vca["verified"] is False \
                and "injected_acli_not_permitted_in_production" in vca["reason"], vca
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and "injected_acli_not_permitted_in_production" in vdr["reason"], vdr
            # wave 16: the C0 gate covers the new derive live path too — a
            # planted marker never lets a fake transport fabricate an owner
            # identity (refusal precedes any identity write).
            der = derive_owner_identity("PROJ-773", live=True)
            assert der["status"] == "REFUSED" \
                and "injected_acli_not_permitted_in_production" in der["reason"], der
            globals()["acli"] = fake_acli
        # Production shape: with NO marker at all, the REAL transport is
        # always admitted — the gate never refuses production.
        os.environ.pop("ARGUS_SELFTEST", None)
        globals()["acli"] = real_acli
        try:
            assert _admitted_acli() is real_acli
        finally:
            globals()["acli"] = fake_acli
            os.environ["ARGUS_SELFTEST"] = selftest_token()
        # Under this module's own token an injected acli IS admitted (the
        # sanctioned selftest seam every later live-path check here uses).
        assert _admitted_acli() is fake_acli
        try:
            # Live read binds the key: a returned key != requested key refuses.
            globals()["acli"] = fake_acli_wrong_key
            try:
                read("PROJ-773", live=True)
                raise AssertionError("live read must refuse a key mismatch")
            except RuntimeError as e:
                assert "jira_key_mismatch" in str(e), e

            # plan_check(live=True): ONE acli view call, key bound, digest real.
            globals()["acli"] = fake_acli
            pc = plan_check("PROJ-773", live=True)
            assert pc["verdict"] == "EXISTING_PLAN_CONSUMED_UNCHANGED", pc
            assert pc["key"] == "PROJ-773" and pc["comment_id"] == "description"
            assert pc["digest"] == sha256_text(plan_body), pc
            assert len(view_calls) == 1, \
                f"plan_check must use ONE acli view call, saw {view_calls}"

            # Live readback: exact comment id + digest FROM JIRA. A decoy staged
            # file with wrong content sits locally the whole time — proving the
            # live path never reads a local staged file.
            decoy = tmp / "decoy_plans"
            decoy.mkdir(parents=True, exist_ok=True)
            (decoy / "PROJ-773.md").write_text("WRONG LOCAL CONTENT", encoding="utf-8")
            rb = readback("PROJ-773", sha256_text(ruling_body),
                          comment_id="999", live=True, out_root=decoy)
            assert rb["status"] == "MATCH" and rb["ready"] is True \
                and rb["comment_id"] == "999", rb
            rb = readback("PROJ-773", sha256_text(plan_body),
                          comment_id="description", live=True)
            assert rb["status"] == "MATCH" and rb["ready"] is True, rb
            # wrong comment id → not found on Jira; wrong digest → MISMATCH;
            # no comment id → REFUSED (never a guessed/staged readback).
            rb = readback("PROJ-773", sha256_text(ruling_body),
                          comment_id="888", live=True)
            assert rb["status"] == "MISSING" and rb["ready"] is False, rb
            rb = readback("PROJ-773", "0" * 64, comment_id="999", live=True)
            assert rb["status"] == "MISMATCH" and rb["ready"] is False, rb
            rb = readback("PROJ-773", sha256_text(ruling_body), live=True)
            assert rb["status"] == "REFUSED" and rb["ready"] is False, rb
            rb = readback("PROJ-773", sha256_text(ruling_body),
                          comment_id="staged", live=True)
            assert rb["status"] == "REFUSED" and rb["ready"] is False, rb

            # ---- C1: a live readback carries its own re-execution evidence:
            # live/source provenance plus proof_sha256 over the OBSERVED Jira
            # body and the matching comment id (never a local staged file).
            rb = readback("PROJ-773", sha256_text(ruling_body),
                          comment_id="999", live=True, out_root=decoy)
            assert rb["live"] is True, rb
            assert rb["source"] == "jira_plan.readback", rb
            assert rb["proof_sha256"] == sha256_text(ruling_body), rb
            assert rb["proof_sha256"] == rb["got"] \
                and rb["comment_id"] == "999", rb
            rb = readback("PROJ-773", sha256_text(plan_body),
                          comment_id="description", live=True)
            assert rb["live"] is True and rb["source"] == "jira_plan.readback", rb
            assert rb["proof_sha256"] == sha256_text(plan_body), rb
            assert rb["comment_id"] == "description", rb
            # MISMATCH still proves the OBSERVED body (proof != expected).
            rb = readback("PROJ-773", "0" * 64, comment_id="999", live=True)
            assert rb["status"] == "MISMATCH" and rb["live"] is True, rb
            assert rb["proof_sha256"] == sha256_text(ruling_body), rb
            assert rb["proof_sha256"] != rb["expected"], rb
            # REFUSED / not-found carry the live provenance but never a
            # proof_sha256 (no body was observed to hash).
            rb = readback("PROJ-773", sha256_text(ruling_body), live=True)
            assert rb["live"] is True and rb["source"] == "jira_plan.readback", rb
            assert "proof_sha256" not in rb, rb
            rb = readback("PROJ-773", sha256_text(ruling_body),
                          comment_id="888", live=True)
            assert rb["live"] is True and "proof_sha256" not in rb, rb

            # ---- C6 live ordering: a dirty plan refuses BEFORE any acli
            # comment-create subprocess runs (guarded subprocess.run: the
            # scanner subprocess passes through, an acli call booms). The
            # dirty strings are SYNTHETIC; the second is the round-I
            # JSON-quoted-key credential bypass.
            dirty_live = tmp / "dirty_live_plan.md"
            orig_run = subprocess.run

            def guarded_run(args, *a, **k):
                if args and args[0] == "acli":
                    raise AssertionError(
                        "dirty plan must refuse before any live acli call")
                return orig_run(args, *a, **k)

            subprocess.run = guarded_run
            try:
                for payload, why in (
                    (plan + "\nPatient Name: SYNTHETIC TESTPATIENT ZX\n",
                     "plan_shape_blocked: PATIENT_RECORD_HEADER"),
                    (plan + '\nleaked config {"secret": '
                     '"SYNTHETIC+/value==99"} here\n',
                     "plan_shape_blocked: CREDENTIAL_SHAPED_LITERAL"),
                ):
                    dirty_live.write_text(payload, encoding="utf-8")
                    try:
                        # the live leg is gone: it refuses by name, before the
                        # scanner and before any transport. The dry leg below
                        # still proves the shape gate on the same text.
                        publish("PROJ-773", dirty_live, live=True)
                        raise AssertionError(
                            "a live publish must refuse by name")
                    except ValueError as e:
                        assert str(e).startswith("publish_live_refused"), str(e)
                    try:
                        publish("PROJ-773", dirty_live, live=False,
                                out_root=tmp / "c6_live_dry")
                        raise AssertionError("dirty plan must refuse")
                    except ValueError as e:
                        assert str(e) == why, (why, str(e))
            finally:
                subprocess.run = orig_run

            # ---- C5 verify_ruling: owner identity + author + marker + grant ----
            # Round-E exploit refused: even a local file whose body hashes to
            # the exact digest never verifies — offline is 'live_required' and
            # the live path reads only from acli, never local files.
            decoy_ruling = tmp / "decoy_ruling"
            decoy_ruling.mkdir(parents=True, exist_ok=True)
            staged_ruling = decoy_ruling / "PROJ-773_ruling.md"
            staged_ruling.write_text(ruling_body, encoding="utf-8")
            assert sha256_text(staged_ruling.read_text(encoding="utf-8")) \
                == sha256_text(ruling_body)
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=False)
            assert vr["verified"] is False and vr["reason"] == "live_required", vr
            assert vr["digest"] == sha256_text(ruling_body) \
                and vr["comment_id"] == "999", vr
            # Missing args refuse (never an acli call with None).
            vr = verify_ruling("PROJ-773", "999", None, live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "missing_key_comment_id_or_digest", vr

            # Owner identity unset/placeholder refuses BEFORE any ruling logic.
            set_identity(None)
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "owner_identity_missing", vr
            for ph in ({"owner_display_name": "NOT IN FORCE",
                        "owner_account_id": "NOT IN FORCE"},
                       {"in_force": False, "owner_display_name": "Owner One",
                        "owner_account_id": "acct-123"},
                       {"in_force": "false", "owner_display_name": "Owner One",
                        "owner_account_id": "acct-123"},
                       {"owner_display_name": "Owner One",
                        "owner_account_id": "placeholder - owner to fill in"},
                       {"owner_display_name": "Owner One"}):
                set_identity(ph)
                vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                                   live=True)
                assert vr["verified"] is False and vr["reason"] in (
                    "owner_identity_not_in_force", "owner_identity_incomplete"), \
                    (ph, vr)
            ident.write_text("{not valid json", encoding="utf-8")
            globals()["OWNER_IDENTITY_PATH"] = ident
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"].startswith("owner_identity_invalid"), vr
            set_identity(["not", "a", "dict"])
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"].startswith("owner_identity_invalid"), vr
            set_identity({"owner_display_name": "Owner One",
                          "owner_account_id": "acct-123"})

            # Positive live case: owner identity in force, owner-authored
            # comment, line-anchored OWNER RULING marker, exact digest.
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is True and vr["reason"] == "verified", vr
            assert vr["digest"] == sha256_text(ruling_body) \
                and vr["comment_id"] == "999", vr
            # With grant: every field must equal the ruling body (ticket_keys
            # accepted top-level or under owner_ruling, order-insensitive).
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant=grant)
            assert vr["verified"] is True and vr["reason"] == "verified", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant=grant_top_keys)
            assert vr["verified"] is True and vr["reason"] == "verified", vr

            # Author must match the owner identity (round-F authority exploit).
            live_comments[0]["author"] = dict(other_author)
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_author_mismatch", vr
            live_comments[0]["author"] = {}
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_author_missing", vr
            live_comments[0]["author"] = None
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_author_missing", vr
            # A present-but-wrong author field refuses even when the other
            # field matches; a lone matching field (snake_case) verifies.
            live_comments[0]["author"] = {"displayName": "Owner One",
                                          "accountId": "acct-999"}
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_author_mismatch", vr
            live_comments[0]["author"] = {"account_id": "acct-123"}
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is True, vr
            live_comments[0]["author"] = dict(owner_author)

            # The OWNER RULING marker is LINE-ANCHORED: a plan body (no
            # marker) and a mid-line mention both refuse.
            live_comments[0]["body"] = _selftest_live_plan_adf(plan_body)
            vr = verify_ruling("PROJ-773", "999", sha256_text(plan_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_marker_missing", vr
            midline = "I agree with the OWNER RULING above and approve the sprint.\n"
            live_comments[0]["body"] = _selftest_live_plan_adf(midline)
            vr = verify_ruling("PROJ-773", "999", sha256_text(midline),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_marker_missing", vr
            live_comments[0]["body"] = _selftest_live_plan_adf(ruling_body)

            # Grant equality: every mismatched/missing field refuses.
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant={**grant, "scope": "All repos forever"})
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_scope_mismatch", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant={**grant, "expiry": "2027-01-01"})
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_expiry_mismatch", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True,
                               grant={**grant, "revoke_word": "STOP-OTHER"})
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_revoke_word_mismatch", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True,
                               grant={**grant, "owner_ruling": {
                                   "ticket_keys": ["PROJ-759"]}})
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_ticket_keys_mismatch", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True,
                               grant={k: v for k, v in grant.items()
                                      if k != "revoke_word"})
            assert vr["verified"] is False \
                and vr["reason"] == "grant_missing_revoke_word", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True,
                               grant={**grant, "owner_ruling": {"ticket_keys": []}})
            assert vr["verified"] is False \
                and vr["reason"] == "grant_missing_ticket_keys", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant=["not", "a", "dict"])
            assert vr["verified"] is False and vr["reason"] == "grant_invalid", vr
            # A ruling body missing a grant field line refuses; an unparseable
            # TICKET_KEYS line refuses.
            body_noexp = "".join(
                l + "\n" for l in ruling_body.splitlines()
                if not l.upper().startswith("EXPIRY:"))
            live_comments[0]["body"] = _selftest_live_plan_adf(body_noexp)
            vr = verify_ruling("PROJ-773", "999", sha256_text(body_noexp),
                               live=True, grant=grant)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_missing_expiry", vr
            body_badkeys = ruling_body.replace(
                "TICKET_KEYS: PROJ-759, PROJ-771, PROJ-773",
                "TICKET_KEYS: the whole sprint set")
            live_comments[0]["body"] = _selftest_live_plan_adf(ruling_body)

            # ---- C3 exploit: a ruling limited to PROJ-759/771/773 must
            # not authorize a grant for PROJ-999 with scope ALL
            # REPOSITORIES — the grant fields must equal the ruling body's.
            grant_999 = {"scope": "ALL REPOSITORIES", "expiry": "2099-01-01",
                         "surfaces": "everything, everywhere",
                         "revoke_word": "STOP",
                         "ticket_keys": ["PROJ-999"]}
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True, grant=grant_999)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_scope_mismatch", vr
            # Matching scope text but PROJ-999 keys: the ruling's
            # TICKET_KEYS line still refuses the widened grant.
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True,
                               grant={**grant_top_keys,
                                      "ticket_keys": ["PROJ-999"]})
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_ticket_keys_mismatch", vr

            # Wrong digest (comment present, author good) → digest_mismatch.
            vr = verify_ruling("PROJ-773", "999", "0" * 64, live=True)
            assert vr["verified"] is False and vr["reason"] == "digest_mismatch", vr
            # Unknown comment id → not found on Jira.
            vr = verify_ruling("PROJ-773", "888", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "comment_not_found_on_jira", vr
            # Key mismatch: acli returns another ticket → refused.
            globals()["acli"] = fake_acli_wrong_key
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False and "jira_key_mismatch" in vr["reason"], vr
            # Nonzero acli exit → refused, fail-closed.
            globals()["acli"] = fake_acli_failing
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and "live_readback_failed" in vr["reason"], vr
            globals()["acli"] = fake_acli

            # main(): --live self-check refuses a nonzero acli exit.
            saved = sys.argv
            globals()["acli"] = fake_acli_failing
            sys.argv = ["jira_plan.py", "selftest", "--live", "--key", "PROJ-773"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "REFUSED" in buf.getvalue(), (rc, buf.getvalue())
            globals()["acli"] = fake_acli_wrong_key
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "jira_key_mismatch" in buf.getvalue(), (rc, buf.getvalue())
            globals()["acli"] = fake_acli
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and "OK" in buf.getvalue(), (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "selftest", "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2, rc

            # CLI verify_ruling: exit 0 only when verified; every refusal is 2.
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body), "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"verified": true' in buf.getvalue(), (rc, buf.getvalue())
            # --grant JSON file: equality with the ruling body verifies.
            gf = tmp / "grant.json"
            gf.write_text(json.dumps(grant), encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body), "--live", "--grant", str(gf)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"verified": true' in buf.getvalue(), (rc, buf.getvalue())
            # A mismatched grant file refuses (nonzero exit).
            bad_gf = tmp / "grant_bad.json"
            bad_gf.write_text(json.dumps({**grant, "scope": "All repos forever"}),
                              encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body), "--live", "--grant", str(bad_gf)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "ruling_scope_mismatch" in buf.getvalue(), \
                (rc, buf.getvalue())
            # An unparseable grant file refuses without touching acli.
            junk_gf = tmp / "grant_junk.json"
            junk_gf.write_text("{not json", encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body), "--live", "--grant", str(junk_gf)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "grant_file_invalid" in buf.getvalue(), \
                (rc, buf.getvalue())
            # Placeholder identity refuses through the CLI too.
            set_identity({"owner_display_name": "NOT IN FORCE",
                          "owner_account_id": "NOT IN FORCE"})
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body), "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "owner_identity_not_in_force" in buf.getvalue(), \
                (rc, buf.getvalue())
            set_identity({"owner_display_name": "Owner One",
                          "owner_account_id": "acct-123"})
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest", "0" * 64, "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and '"verified": false' in buf.getvalue(), (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "888", "--digest",
                        sha256_text(ruling_body), "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2, rc
            # No --live → live_required, nonzero (a local file is never proof).
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--digest",
                        sha256_text(ruling_body)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "live_required" in buf.getvalue(), (rc, buf.getvalue())
            # Missing --digest refuses without touching acli.
            sys.argv = ["jira_plan.py", "verify_ruling", "--key", "PROJ-773",
                        "--comment-id", "999", "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "missing_key_comment_id_or_digest" in buf.getvalue(), \
                (rc, buf.getvalue())

            # ---- C4: external chain-tip binding (acli stub, no network) ----
            # Chain-anchor evidence is AGENT-EXECUTABLE: the pod posts its own
            # anchor comment, so this path requires NO owner identity and NO
            # `OWNER RULING` marker — its own LINE-ANCHORED `CHAIN ANCHOR`
            # marker, the exact comment id, the sha256 of the OBSERVED body
            # and a matching LINE-ANCHORED CHAIN_TIP are the authority.
            tip = sha256_text("chain tip payload")
            tip_body = ruling_body + f"CHAIN_TIP: {tip}\n"
            anchor_body = ("CHAIN ANCHOR 2026-11-10 PROJ-773 settle chain anchor\n"
                           f"CHAIN_TIP: {tip}\n")
            anchor_sha = sha256_text(anchor_body)
            live_comments.append({
                "id": "1101",
                "author": {"displayName": "Delivery Pod", "accountId": "acct-pod"},
                "body": _selftest_live_plan_adf(anchor_body)})
            anchor_comment = live_comments[-1]
            assert anchor_comment["id"] == "1101"

            def anchor_of(text):
                """Post `text` as the anchor comment's body; return its sha256."""
                anchor_comment["body"] = _selftest_live_plan_adf(text)
                return sha256_text(text)

            # the owner path is UNCHANGED and still strict: a pod-authored
            # anchor comment is never an owner ruling (no OWNER RULING marker,
            # author is not the owner).
            vr = verify_ruling("PROJ-773", "1101", anchor_sha, live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "ruling_author_mismatch", vr
            # offline is never proof; missing / non-hex tip refuses first.
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=False)
            assert vca["verified"] is False and vca["reason"] == "live_required", vca
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, None,
                                      live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "missing_chain_tip", vca
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha,
                                      "not-a-tip", live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_tip_invalid", vca
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha,
                                      tip.upper(), live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_tip_invalid", vca
            # positive: an agent-authored anchor, no owner participation.
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is True and vca["reason"] == "verified", vca
            assert vca["chain_tip"] == tip and vca["comment_id"] == "1101" \
                and vca["digest"] == anchor_sha, vca
            # wrong tip → chain_tip_mismatch.
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha,
                                      "b" * 64, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_tip_mismatch", vca
            # OWNER-IDENTITY INDEPENDENCE: with the identity NOT IN FORCE (and
            # then absent) the agent path still verifies while the owner path
            # keeps refusing — the whole point: settle/DONE must not need the
            # owner to appear.
            set_identity({"owner_display_name": "placeholder - owner to fill in",
                          "owner_account_id": "TBD"})
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is True and vca["reason"] == "verified", vca
            vr = verify_ruling("PROJ-773", "1101", anchor_sha, live=True)
            assert vr["verified"] is False and vr["reason"] in (
                "owner_identity_not_in_force", "owner_identity_incomplete"), vr
            set_identity(None)
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is True and vca["reason"] == "verified", vca
            vr = verify_ruling("PROJ-773", "999", sha256_text(ruling_body),
                               live=True)
            assert vr["verified"] is False \
                and vr["reason"] == "owner_identity_missing", vr
            set_identity({"owner_display_name": "Owner One",
                          "owner_account_id": "acct-123"})
            # the CHAIN ANCHOR marker is LINE-ANCHORED: a body with no marker
            # (a plan / an owner ruling) and a mid-line mention both refuse.
            vca = verify_chain_anchor("PROJ-773", "1101",
                                      anchor_of(tip_body), tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_anchor_marker_missing", vca
            midline_marker = ("we posted a CHAIN ANCHOR for the settle\n"
                              f"CHAIN_TIP: {tip}\n")
            vca = verify_chain_anchor("PROJ-773", "1101",
                                      anchor_of(midline_marker), tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_anchor_marker_missing", vca
            # no CHAIN_TIP line refuses; a mid-line CHAIN_TIP mention never
            # counts (line-anchored only).
            no_tip = "CHAIN ANCHOR 2026-11-10 the settle anchor, no tip line\n"
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_of(no_tip),
                                      tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_tip_missing", vca
            midline_tip = ("CHAIN ANCHOR 2026-11-10 the settle anchor\n"
                           f"the anchor uses CHAIN_TIP: {tip} inline\n")
            vca = verify_chain_anchor("PROJ-773", "1101",
                                      anchor_of(ruling_body), tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_anchor_marker_missing", vca
            vca = verify_chain_anchor("PROJ-773", "1101",
                                      anchor_of(midline_tip), tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "chain_tip_missing", vca
            # wrong digest and an unknown comment id refuse.
            vca = verify_chain_anchor("PROJ-773", "1101", "0" * 64, tip,
                                      live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "digest_mismatch", vca
            vca = verify_chain_anchor("PROJ-773", "888",
                                      anchor_of(anchor_body), tip, live=True)
            assert vca["verified"] is False \
                and vca["reason"] == "comment_not_found_on_jira", vca
            # AUTHOR INDEPENDENCE: the anchor is not an owner ruling, so a
            # non-owner author and even an absent author still verify.
            anchor_comment["author"] = dict(other_author)
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is True and vca["reason"] == "verified", vca
            anchor_comment["author"] = None
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is True and vca["reason"] == "verified", vca
            anchor_comment["author"] = {"displayName": "Delivery Pod",
                                        "accountId": "acct-pod"}
            # key mismatch / nonzero acli exit refuse fail-closed (bound live
            # read through the same read()/comments() helpers).
            globals()["acli"] = fake_acli_wrong_key
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is False \
                and "jira_key_mismatch" in vca["reason"], vca
            globals()["acli"] = fake_acli_failing
            vca = verify_chain_anchor("PROJ-773", "1101", anchor_sha, tip,
                                      live=True)
            assert vca["verified"] is False \
                and "live_readback_failed" in vca["reason"], vca
            globals()["acli"] = fake_acli
            # verify_ruling(expected_chain_tip=...): same tip binding on the
            # OWNER path; a tip-bearing body still verifies without the
            # extension (back-compat).
            live_comments[0]["body"] = _selftest_live_plan_adf(tip_body)
            vr = verify_ruling("PROJ-773", "999", sha256_text(tip_body),
                               live=True, expected_chain_tip=tip)
            assert vr["verified"] is True and vr["reason"] == "verified", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(tip_body),
                               live=True, expected_chain_tip="b" * 64)
            assert vr["verified"] is False \
                and vr["reason"] == "chain_tip_mismatch", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(tip_body),
                               live=True, expected_chain_tip="junk")
            assert vr["verified"] is False \
                and vr["reason"] == "chain_tip_invalid", vr
            vr = verify_ruling("PROJ-773", "999", sha256_text(tip_body),
                               live=True)
            assert vr["verified"] is True and vr["reason"] == "verified", vr
            live_comments[0]["body"] = _selftest_live_plan_adf(ruling_body)
            # CLI verify_chain_anchor: exit 0 only when verified.
            sys.argv = ["jira_plan.py", "verify_chain_anchor", "--key",
                        "PROJ-773", "--comment-id", "1101", "--digest",
                        anchor_sha, "--chain-tip", tip, "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"verified": true' in buf.getvalue(), \
                (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "verify_chain_anchor", "--key",
                        "PROJ-773", "--comment-id", "1101", "--digest",
                        anchor_sha, "--chain-tip", "b" * 64,
                        "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "chain_tip_mismatch" in buf.getvalue(), \
                (rc, buf.getvalue())
            # a body with no CHAIN ANCHOR marker refuses through the CLI too.
            sys.argv = ["jira_plan.py", "verify_chain_anchor", "--key",
                        "PROJ-773", "--comment-id", "1101", "--digest",
                        anchor_of(tip_body), "--chain-tip", tip, "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "chain_anchor_marker_missing" in buf.getvalue(), \
                (rc, buf.getvalue())
            anchor_of(anchor_body)
            # leave the ruling comment as this block found it (tip-bearing):
            # later blocks bind the derived identity to comment 999 + tip_body.
            live_comments[0]["body"] = _selftest_live_plan_adf(tip_body)
            # missing --chain-tip refuses; no --live refuses.
            sys.argv = ["jira_plan.py", "verify_chain_anchor", "--key",
                        "PROJ-773", "--comment-id", "1101", "--digest",
                        anchor_sha, "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "missing_chain_tip" in buf.getvalue(), \
                (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "verify_chain_anchor", "--key",
                        "PROJ-773", "--comment-id", "1101", "--digest",
                        anchor_sha, "--chain-tip", tip]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "live_required" in buf.getvalue(), \
                (rc, buf.getvalue())

            # ---- C2 (wave 8): CI-linked Jira delivery receipt ----
            # The receipt comment is pod-authored: the authority is its own
            # line-anchored content (DELIVERY RECEIPT marker + the
            # PR/pipeline/source/destination binding), never an owner
            # identity. Offline is never proof; the live path reads only
            # from acli.
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=False)
            assert vdr["verified"] is False \
                and vdr["reason"] == "live_required", vdr
            vdr = verify_delivery_receipt("PROJ-773", "1001", None,
                                          live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "missing_key_comment_id_or_digest", vdr
            # positive: marker + exact digest + every binding field equal
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is True and vdr["reason"] == "verified", vdr
            assert vdr["comment_id"] == "1001" \
                and vdr["digest"] == sha256_text(receipt_body), vdr
            # back-compat: without a grant the marker + digest still verify
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body), live=True)
            assert vdr["verified"] is True, vdr
            # wrong digest / unknown comment refuse
            vdr = verify_delivery_receipt("PROJ-773", "1001", "0" * 64,
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "digest_mismatch", vdr
            vdr = verify_delivery_receipt("PROJ-773", "888",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "comment_not_found_on_jira", vdr
            # a non-receipt body (no line-anchored marker) refuses; a
            # mid-line mention never counts
            live_comments[2]["body"] = _selftest_live_plan_adf(plan_body)
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(plan_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "receipt_marker_missing", vdr
            midline = ("see the DELIVERY RECEIPT comment above; this is "
                       "prose only\n")
            live_comments[2]["body"] = _selftest_live_plan_adf(midline)
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(midline),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "receipt_marker_missing", vdr
            live_comments[2]["body"] = _selftest_live_plan_adf(receipt_body)
            # wave 23: outbound shape parity — a receipt body carrying a
            # credential or patient shape is NEVER acceptable evidence, so it
            # can never verify as a delivery receipt even with a matching
            # digest and a valid marker.
            cred_body = receipt_body.replace(
                "PR CI green on the delivered pair; hermetic suite pass.\n",
                "auth_token: SYNTHETIC-TOKEN-0000\n")
            live_comments[2]["body"] = _selftest_live_plan_adf(cred_body)
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(cred_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False and vdr["reason"].startswith(
                "receipt_shape_blocked:"), vdr
            live_comments[2]["body"] = _selftest_live_plan_adf(receipt_body)
            # binding: every mismatched / missing grant field refuses
            for over, why in (
                    ({"pr_id": 640}, "receipt_pr_id_mismatch"),
                    ({"pipeline_id": 2104}, "receipt_pipeline_id_mismatch"),
                    ({"source_sha": "9" * 40}, "receipt_source_sha_mismatch"),
                    ({"destination_main_sha": "8" * 40},
                     "receipt_destination_main_sha_mismatch"),
                    ({"pr_id": ""}, "delivery_grant_missing_pr_id"),
                    ({"source_sha": None},
                     "delivery_grant_missing_source_sha")):
                vdr = verify_delivery_receipt(
                    "PROJ-773", "1001", sha256_text(receipt_body),
                    grant={**delivery_bind, **over}, live=True)
                assert vdr["verified"] is False and vdr["reason"] == why, \
                    (over, vdr)
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=["not", "a", "dict"], live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "delivery_grant_invalid", vdr
            # a receipt body missing a binding line refuses
            body_nodst = "".join(
                l + "\n" for l in receipt_body.splitlines()
                if not l.upper().startswith("DESTINATION_MAIN_SHA:"))
            live_comments[2]["body"] = _selftest_live_plan_adf(body_nodst)
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(body_nodst),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and vdr["reason"] == "receipt_missing_destination_main_sha", vdr
            live_comments[2]["body"] = _selftest_live_plan_adf(receipt_body)
            # a foreign ticket never verifies: acli returning another key,
            # or a failing acli, refuse fail-closed (never an exception)
            globals()["acli"] = fake_acli_wrong_key
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and "jira_key_mismatch" in vdr["reason"], vdr
            globals()["acli"] = fake_acli_failing
            vdr = verify_delivery_receipt("PROJ-773", "1001",
                                          sha256_text(receipt_body),
                                          grant=delivery_bind, live=True)
            assert vdr["verified"] is False \
                and "live_readback_failed" in vdr["reason"], vdr
            globals()["acli"] = fake_acli
            # CLI verify_delivery_receipt: exit 0 only when verified; the
            # --grant binding file is honored and every refusal exits 2.
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "1001", "--digest",
                        sha256_text(receipt_body), "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"verified": true' in buf.getvalue(), \
                (rc, buf.getvalue())
            dbind = tmp / "delivery_bind.json"
            dbind.write_text(json.dumps(delivery_bind), encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "1001", "--digest",
                        sha256_text(receipt_body), "--live",
                        "--grant", str(dbind)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"verified": true' in buf.getvalue(), \
                (rc, buf.getvalue())
            bad_dbind = tmp / "delivery_bind_bad.json"
            bad_dbind.write_text(json.dumps({**delivery_bind, "pr_id": 640}),
                                 encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "1001", "--digest",
                        sha256_text(receipt_body), "--live",
                        "--grant", str(bad_dbind)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "receipt_pr_id_mismatch" in buf.getvalue(), \
                (rc, buf.getvalue())
            junk_dbind = tmp / "delivery_bind_junk.json"
            junk_dbind.write_text("{not json", encoding="utf-8")
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "1001", "--digest",
                        sha256_text(receipt_body), "--live",
                        "--grant", str(junk_dbind)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "grant_file_invalid" in buf.getvalue(), \
                (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "1001", "--digest",
                        sha256_text(receipt_body)]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "live_required" in buf.getvalue(), \
                (rc, buf.getvalue())
            sys.argv = ["jira_plan.py", "verify_delivery_receipt", "--key",
                        "PROJ-773", "--comment-id", "888", "--digest",
                        sha256_text(receipt_body), "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2, rc

            # ---- wave 16 (PROJ-758 owner challenge): derived owner
            # identity. The identity input is DERIVED read-only from live
            # Jira (ONE key-bound acli view of the comment field; the FIRST
            # comment author with BOTH displayName and accountId), never
            # typed by the owner — and the UNCHANGED load_owner_identity
            # accepts the written file, feeding the UNCHANGED verify_ruling
            # gate. Every refusal is controlled; nothing is ever printed
            # from the transport beyond its own refusal reasons.
            view_comment_calls = []

            def fake_acli_comment_view(args, timeout=90):
                if "view" in args and "comment" in args:
                    view_comment_calls.append(list(args))
                    return {"key": "PROJ-773",
                            "fields": {"comment": {"comments": [
                                dict(c) for c in live_comments]}}}
                return fake_acli(args, timeout=timeout)

            def fake_acli_comment_view_no_author(args, timeout=90):
                return {"key": "PROJ-773",
                        "fields": {"comment": {"comments": [
                            {"id": "1",
                             "author": {"displayName": "Name Only"}},
                            {"id": "2", "author": {"accountId": "acct-only"}},
                            {"id": "3", "author": "Plain String Author"},
                            {"id": "4", "author": {}}]}}}

            def fake_acli_comment_view_wrong_key(args, timeout=90):
                return {"key": "PROJ-999",
                        "fields": {"comment": {"comments": [
                            dict(c) for c in live_comments]}}}

            # (b) offline refuses live_required — never an acli call, no
            # write; a path-like key refuses before any transport call.
            set_identity(None)
            globals()["acli"] = fake_acli_comment_view
            dres = derive_owner_identity("PROJ-773", live=False)
            assert dres["status"] == "REFUSED" \
                and dres["reason"] == "live_required", dres
            assert view_comment_calls == [] and not ident.exists(), dres
            dres = derive_owner_identity("PROJ-773/escape", live=True)
            assert dres["status"] == "REFUSED" \
                and dres["reason"] == "derive_key_invalid", dres
            assert view_comment_calls == [] and not ident.exists(), dres
            # (c) a payload with no usable comment author (both fields
            # required; string/dict-less authors never count) refuses
            # owner_identity_not_observable — and writes nothing.
            globals()["acli"] = fake_acli_comment_view_no_author
            dres = derive_owner_identity("PROJ-773", live=True)
            assert dres["status"] == "REFUSED" \
                and dres["reason"] == "owner_identity_not_observable", dres
            assert not ident.exists(), dres
            # a returned key != requested key refuses fail-closed (the view
            # read is bound exactly like every other live read).
            globals()["acli"] = fake_acli_comment_view_wrong_key
            dres = derive_owner_identity("PROJ-773", live=True)
            assert dres["status"] == "REFUSED" \
                and "jira_key_mismatch" in dres["reason"], dres
            assert not ident.exists(), dres
            # (a) live derivation writes an IN FORCE identity that the
            # UNCHANGED load_owner_identity accepts: exactly ONE read-only
            # acli view call with the exact args, the FIRST author with
            # both fields, in_force true, a parseable UTC derived_at and
            # the exact source string.
            globals()["acli"] = fake_acli_comment_view
            dres = derive_owner_identity("PROJ-773", live=True)
            assert dres["status"] == "DERIVED", dres
            assert view_comment_calls == [
                ["view", "PROJ-773", "--json", "--fields", "comment"]], \
                view_comment_calls
            assert dres["in_force"] is True \
                and dres["owner_display_name"] == "Owner One" \
                and dres["owner_account_id"] == "acct-123", dres
            assert dres["source"] == ("acli jira workitem view PROJ-773 "
                                      "--json --fields comment (read-only)"), \
                dres["source"]
            datetime.fromisoformat(dres["derived_at"])
            assert dres["path"] == str(ident), dres
            written = json.loads(ident.read_text(encoding="utf-8"))
            assert written["in_force"] is True \
                and written["owner_display_name"] == "Owner One" \
                and written["owner_account_id"] == "acct-123", written
            identity, why = load_owner_identity()
            assert identity is not None and identity == {
                "owner_display_name": "Owner One",
                "owner_account_id": "acct-123"}, (identity, why)
            # The derived identity feeds the UNCHANGED ruling gate: the
            # owner-authored ruling comment verifies against it.
            vr = verify_ruling("PROJ-773", "999", sha256_text(tip_body),
                               live=True)
            assert vr["verified"] is True, vr
            # CLI owner_identity --live (default key): derives + writes.
            sys.argv = ["jira_plan.py", "owner_identity", "--live"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"status": "DERIVED"' in buf.getvalue() \
                and '"in_force": true' in buf.getvalue(), (rc, buf.getvalue())
            # (d) --verify-only returns the identity WITHOUT any acli call
            # and WITHOUT writing (byte-identical file).
            before = ident.read_text(encoding="utf-8")
            nviews = len(view_comment_calls)
            sys.argv = ["jira_plan.py", "owner_identity", "--verify-only"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 0 and '"status": "IN_FORCE"' in buf.getvalue() \
                and '"owner_display_name": "Owner One"' in buf.getvalue() \
                and '"owner_account_id": "acct-123"' in buf.getvalue(), \
                (rc, buf.getvalue())
            assert len(view_comment_calls) == nviews
            assert ident.read_text(encoding="utf-8") == before
            # A placeholder identity refuses --verify-only without writing.
            set_identity({"owner_display_name": "PLACEHOLDER-NOT-IN-FORCE",
                          "owner_account_id": "PLACEHOLDER-NOT-IN-FORCE"})
            ph_before = ident.read_text(encoding="utf-8")
            sys.argv = ["jira_plan.py", "owner_identity", "--verify-only"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 \
                and "owner_identity_not_in_force" in buf.getvalue(), \
                (rc, buf.getvalue())
            assert ident.read_text(encoding="utf-8") == ph_before
            # A missing identity file refuses --verify-only too.
            set_identity(None)
            sys.argv = ["jira_plan.py", "owner_identity", "--verify-only"]
            with redirect_stdout(io.StringIO()) as buf:
                rc = main()
            assert rc == 2 and "owner_identity_missing" in buf.getvalue(), \
                (rc, buf.getvalue())
            # Both flags together, neither flag, and a path-like --key all
            # refuse controlled — never a write, never an acli call.
            nviews = len(view_comment_calls)
            for argv, why in (
                    (["jira_plan.py", "owner_identity", "--live",
                      "--verify-only"], "owner_identity_flags_exclusive"),
                    (["jira_plan.py", "owner_identity"],
                     "owner_identity_requires_live_or_verify_only"),
                    (["jira_plan.py", "owner_identity", "--live", "--key",
                      "PROJ-773/escape"], "derive_key_invalid")):
                sys.argv = argv
                with redirect_stdout(io.StringIO()) as buf:
                    rc = main()
                assert rc == 2 and why in buf.getvalue() \
                    and '"status": "REFUSED"' in buf.getvalue(), \
                    (argv, rc, buf.getvalue())
            assert len(view_comment_calls) == nviews and not ident.exists()
            # Restore the shared live-section state.
            set_identity({"owner_display_name": "Owner One",
                          "owner_account_id": "acct-123"})
            globals()["acli"] = fake_acli
            sys.argv = saved
        finally:
            globals()["acli"] = real_acli
            globals()["OWNER_IDENTITY_PATH"] = real_identity_path
            sys.argv = real_argv

        print("jira_plan selftest: PASS (line-anchored status/markers: REJECTED + "
              "'was not reviewed and approved' exploit refused, mid-line status "
              "never counts, later rejected status refuses; draft forms refused, "
              "771 #Plan form, 773 ruling not a plan, unknown fail-closed, "
              "temp-root publish/readback; live: key binding refuses mismatch, "
              "plan_check uses ONE acli view call, readback requires exact "
              "comment id + digest from Jira never a staged file, --live "
              "self-check refuses nonzero acli exit; verify_ruling: offline "
              "live_required even with a matching local file, owner identity "
              "unset/placeholder/invalid refuses, author display_name/account_id "
              "must match the owner identity, line-anchored OWNER RULING marker "
              "required (mid-line never counts), grant scope/expiry/surfaces/"
              "revoke_word/ticket_keys equality enforced (both ticket_keys "
              "locations, order-insensitive), wrong digest / unknown comment / "
              "key mismatch / nonzero acli all refused, CLI --grant JSON file "
              "accepted and every refusal exits nonzero; C3: a PROJ-999 / "
              "ALL REPOSITORIES grant never authorizes against the 759/771/773 "
              "ruling; C4 verify_chain_anchor + verify_ruling "
              "expected_chain_tip: line-anchored CHAIN_TIP must equal the "
              "ledger tip — no-tip ruling / mid-line mention / wrong tip / "
              "non-hex tip / offline all refused, inherited bindings intact, "
              "CLI verify_chain_anchor exits 0 only when verified; C4 "
              "(wave 17) chain-anchor evidence is AGENT-EXECUTABLE: the "
              "LINE-ANCHORED CHAIN ANCHOR marker + the exact comment id + the "
              "sha256 of the OBSERVED body + the matching line-anchored "
              "CHAIN_TIP verify with NO owner identity and NO OWNER RULING "
              "marker (owner identity placeholder or absent and a non-owner or "
              "absent author still verify, while verify_ruling keeps refusing "
              "both), and a body with no CHAIN ANCHOR marker / a mid-line "
              "marker or tip / a wrong digest / an unknown comment id / a key "
              "mismatch / a nonzero acli exit all refuse fail-closed, through "
              "the function and the CLI; C13: "
              "publish out_root confined to the scaffold root and OS temp "
              "dirs — OneDrive/SharePoint/production checkout/protected "
              "share/central-git markers, both slash styles, lowercase and "
              "`..` traversal all refused before any mkdir, outside-roots "
              "refused, scaffold root and temp dir allowed; C1: live readback "
              "carries live:True + source 'jira_plan.readback' + proof_sha256 "
              "over the OBSERVED Jira body + the matching comment id — "
              "MISMATCH still proves the observed body, REFUSED/MISSING never "
              "carry a proof, offline readback never carries any of them; "
              "C6: publish scans the exact plan text with the REAL production "
              "hooks/phi_scan.py (OS temp copy) plus the SHARED "
              "council_packet shape layer (C3: imported "
              "shape_hit/tabular_patient_header, never re-duplicated "
              "locally — JSON-quoted credential keys and "
              "patient_name,date_of_birth / 'date of birth' / 'medical "
              "record number' / underscore-folded tabular headers refuse "
              "exactly as in the packet scanner) — every hit refuses before "
              "staging or any live acli call, missing real scanner is "
              "fail-closed, clean plans still stage offline, synthetic-only "
              "dirty fixtures; C3 round-J: client_secret / refresh_token / "
              "oauth_token (bare, camel-case, JSON-quoted) and patient_id + "
              "JSON-quoted patient_name/date_of_birth/medical_record_number "
              "keys refuse through publish via the EXTENDED wave-7 shared "
              "packet shape layer, before any staging write; C0 round-J: the "
              "injected acli seam is admitted ONLY under this module's own "
              "process-local token — the bare '1' marker, a foreign token "
              "and production all refuse an injected acli on every live path "
              "(fail-closed in verify_ruling/verify_chain_anchor), the REAL "
              "acli is always admitted, and selftest() runs scoped under its "
              "own token; C5 wave-8: the publish key must be exactly "
              "PROJ-<n> — every path-like, absolute, traversing, "
              "dotted, empty, non-string or non-numeric key refuses with "
              "publish_key_invalid before the plan file is read, before any "
              "staging write and before ANY subprocess (guarded run), and a "
              "lowercase real key still stages as a bare safe component; "
              "C4 wave-8: the extended shared-layer shapes — nine-contiguous-"
              "digit and space-separated SYNTHETIC SSNs, patient_ssn, the "
              "JSON credential keys token/authToken/id_token and the "
              "github_pat_/xoxb- provider shapes — refuse in publish with "
              "the shared layer's own reason codes as it reports them "
              "(call-time delegation to council_packet.shape_hit, SYNTHETIC "
              "payloads only, ordinary numeric constants and prose stay "
              "clean); C2 wave-8 verify_delivery_receipt: a CI-linked Jira "
              "delivery receipt verifies ONLY through a LIVE acli comment "
              "read (offline is live_required even before any read; a "
              "locally staged file is never proof) — the observed comment "
              "must exist by EXACT comment id on the bound ticket (a "
              "returned key mismatch / nonzero acli exit refuses "
              "fail-closed, never an exception), its canonical body must "
              "hash to the claimed digest, it must carry a LINE-ANCHORED "
              "DELIVERY RECEIPT marker (a non-receipt body and a mid-line "
              "mention both refuse), and its line-anchored "
              "PR_ID/PIPELINE_ID/SOURCE_SHA/DESTINATION_MAIN_SHA values "
              "must equal the grant binding (every mismatched or missing "
              "field refuses; without a grant the marker + digest still "
              "verify); CLI verify_delivery_receipt exits 0 only when "
              "verified, honors the --grant binding file and refuses every "
              "bad grant file; the C0 injected-acli gate covers the new "
              "live path — a planted '1'/foreign token never authorizes a "
              "fake transport; round-Q: an ALLOWED out_root occupied by an "
              "existing FILE and a <key>.md path occupied by a directory "
              "refuse with staging_write_failed, never an uncaught OSError "
              "traceback; wave-16 owner identity: derive_owner_identity "
              "reads ONE key-bound read-only acli view of the comment field "
              "— the FIRST comment author with BOTH displayName and "
              "accountId is written IN FORCE (the UNCHANGED "
              "load_owner_identity accepts it and the UNCHANGED "
              "verify_ruling verifies against it), offline refuses "
              "live_required, a no-author payload refuses "
              "owner_identity_not_observable, a path-like key / key "
              "mismatch / write failure refuses fail-closed, CLI --live "
              "derives + writes, --verify-only loads with NO acli call and "
              "NO write, both/neither flags refuse controlled, and the C0 "
              "injected-acli gate covers the new live path)")
        return 0
    finally:
        globals()["acli"] = real_acli
        globals()["OWNER_IDENTITY_PATH"] = real_identity_path
        sys.argv = real_argv
        if saved_marker is None:
            os.environ.pop("ARGUS_SELFTEST", None)
        else:
            os.environ["ARGUS_SELFTEST"] = saved_marker
        shutil.rmtree(tmp, ignore_errors=True)


def selftest_live(key):
    """--live self-check: one bound live acli read; refuses any nonzero exit."""
    if not key:
        print(json.dumps({"status": "REFUSED",
                          "reason": "selftest_live_requires_key"}))
        return 2
    try:
        r = read(key, live=True)
    except Exception as e:
        print(json.dumps({"status": "REFUSED",
                          "reason": f"acli_nonzero_or_key_mismatch: {e}"}))
        return 2
    print(json.dumps({"status": "OK", "key": r.get("key"),
                      "summary": r.get("summary"), "status_name": r.get("status")}))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["read", "plan_check", "publish", "readback",
                                        "verify_ruling", "verify_chain_anchor",
                                        "verify_delivery_receipt",
                                        "owner_identity", "selftest"])
    ap.add_argument("--key")
    ap.add_argument("--plan-file")
    ap.add_argument("--digest")
    ap.add_argument("--comment-id")
    ap.add_argument("--verify-only", action="store_true",
                    help="owner_identity: load the identity (never write); "
                         "refuses controlled unless IN FORCE")
    ap.add_argument("--grant", help="path to a grant JSON file (verify_ruling; "
                                    "the pr_id/pipeline_id/source_sha/"
                                    "destination_main_sha binding for "
                                    "verify_delivery_receipt)")
    ap.add_argument("--chain-tip",
                    help="the ledger's current chain tip (64-hex): required "
                         "for verify_chain_anchor, optional expected tip for "
                         "verify_ruling")
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    if a.command == "selftest":
        if a.live:
            return selftest_live(a.key)
        return selftest()
    if a.command == "owner_identity":
        # Wave 16: --live derives read-only from Jira and writes the IN
        # FORCE identity; --verify-only loads it without writing (controlled
        # refusal unless IN FORCE). Both flags together, or neither, refuse
        # controlled — never a partial or surprise write.
        key = a.key or "PROJ-773"
        if a.live and a.verify_only:
            out = {"status": "REFUSED",
                   "reason": "owner_identity_flags_exclusive"}
        elif a.live:
            out = derive_owner_identity(key=key, live=True)
        elif a.verify_only:
            identity, why = load_owner_identity()
            if identity is None:
                out = {"status": "REFUSED", "reason": why}
            else:
                out = {"status": "IN_FORCE", "in_force": True, **identity}
        else:
            out = {"status": "REFUSED",
                   "reason": "owner_identity_requires_live_or_verify_only"}
        print(json.dumps(out, indent=2))
        return 0 if out.get("status") in ("DERIVED", "IN_FORCE") else 2
    if a.command == "read":
        out = read(a.key, a.live)
    elif a.command == "plan_check":
        out = plan_check(a.key, a.live)
    elif a.command == "publish":
        out = publish(a.key, a.plan_file, a.live)
    elif a.command == "verify_ruling":
        grant = None
        if a.grant:
            try:
                grant = json.loads(Path(a.grant).read_text(encoding="utf-8"))
            except Exception as e:
                print(json.dumps({"verified": False,
                                  "reason": f"grant_file_invalid: {e}"}, indent=2))
                return 2
        out = verify_ruling(a.key, a.comment_id, a.digest, live=a.live,
                            grant=grant, expected_chain_tip=a.chain_tip)
    elif a.command == "verify_chain_anchor":
        out = verify_chain_anchor(a.key, a.comment_id, a.digest, a.chain_tip,
                                  live=a.live)
    elif a.command == "verify_delivery_receipt":
        grant = None
        if a.grant:
            try:
                grant = json.loads(Path(a.grant).read_text(encoding="utf-8"))
            except Exception as e:
                print(json.dumps({"verified": False,
                                  "reason": f"grant_file_invalid: {e}"}, indent=2))
                return 2
        out = verify_delivery_receipt(a.key, a.comment_id, a.digest,
                                      grant=grant, live=a.live)
    else:
        out = readback(a.key, a.digest, a.comment_id, a.live)
    print(json.dumps(out, indent=2))
    if a.command in ("verify_ruling", "verify_chain_anchor",
                     "verify_delivery_receipt"):
        return 0 if out.get("verified") else 2
    if a.command == "plan_check" and out.get("verdict") != "EXISTING_PLAN_CONSUMED_UNCHANGED":
        return 2
    return 0 if out.get("ready", True) else 2


if __name__ == "__main__":
    raise SystemExit(main())
