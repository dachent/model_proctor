"""council.py — the council runner (COU-2) and its off-the-approval-path rule (COU-4).

A council round is blind: each reviewer gets the pinned artifact and one seeded
contradiction, never the author and never another reviewer's verdict. A verdict
is bound to the artifact hash it was sent; a verdict without it, with another
hash, off the reviewer's configured route chain, or missing the seeded
contradiction is VOID. A provider timeout or a malformed reply is a reviewer
failure, never a verdict. Rounds stop at the tier's cap (3.3 table): a clean
round ends the loop; at the cap, a change nobody has read gets exactly one more
read bound to its hash, and no round follows; the record is then NOT CONVERGED
with every open finding, the chair's summary and the dissent. Two rounds in a
row with a blocker of the same class ask for a REDESIGN on a plan and are
ADVICE on code.

Rows are written only by the runner: a plan round goes through
`Ledger.record_plan_round` behind a module-private authority. COU-4 holds by
construction: this module is imported by no approval path (proved by
`tests/test_cou4_import_scan.py`), a council PASS never grants an approval, and
code councils write no row at all.

The provider call is one small stdlib HTTP function, `http_post_json`. Only
recorded replies run through it here (R10, R16: no live council before GD).

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/council.py check --packet p.json --reply r.json
  python packages/arguspilot/council.py replay --case case.json [--db db --plan-id id]
  python packages/arguspilot/council.py fuzz --seed 3 --count 25
"""
from __future__ import annotations

import argparse
import json
import random
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
for _path in (str(_REPO / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import falsifier  # noqa: E402
import gate_base  # noqa: E402

CONTROLS = (
    "cou-2-verdict-without-hash-refused",
    "cou-2-cap-one-extra-read",
)

VERDICTS = ("PASS", "FAIL", "NOT CONVERGED", "VOID")
REVIEW_VERDICTS = ("PASS", "FAIL")
SEVERITIES = ("blocker", "note")

# 3.3 table: council shape by tier. T0 has none; T1 is one disproof from
# another family and no chair; T2 is two blind reviewers and a chair, one
# round; T3 is three blind reviewers from at least two families and a chair,
# cap two rounds.
REVIEWERS = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
ROUND_CAP = {"T0": 0, "T1": 1, "T2": 1, "T3": 2}
MIN_FAMILIES = {"T0": 0, "T1": 1, "T2": 2, "T3": 2}
CHAIR = {"T0": False, "T1": False, "T2": True, "T3": True}

DEFAULT_TIMEOUT_S = 30
DEFAULT_URL = "http://council.invalid/v1/review"

COUNCIL_VERDICT_REFUSED = "council_verdict_refused"
COUNCIL_VERDICT_HASH_MISMATCH = "council_verdict_hash_mismatch"
COUNCIL_CONTRADICTION_MISSING = "council_contradiction_missing"
COUNCIL_OFF_CHAIN = "council_off_chain"
COUNCIL_REPLY_MALFORMED = "council_reply_malformed"
COUNCIL_PROVIDER_FAILED = "council_provider_failed"
COUNCIL_ROW_REFUSED = "council_row_refused"
COUNCIL_CASE_REFUSED = "council_case_refused"
COUNCIL_PACKET_REFUSED = "council_packet_refused"
COUNCIL_AUTHOR_REVIEWER = "council_author_reviewer"
COUNCIL_REPLAY_MISMATCH = "council_replay_mismatch"

_REPLY_FIELDS = {"reviewer_id", "artifact_sha256", "verdict", "findings",
                 "contradiction", "model", "route"}
_FINDING_FIELDS = {"id", "class", "severity", "claim"}
_CASE_FIELDS = {"schema", "case_id", "synthesized", "note", "artifact",
                "author", "reviewers", "chair", "contradiction",
                "packet_text", "rounds", "final_artifact_sha256",
                "chair_reply", "chair_summary", "extra_reply", "expected"}
_REVIEWER_FIELDS = {"id", "family", "model", "route", "chain"}


class ProviderFailure(RuntimeError):
    """The provider did not answer; a failure, never a verdict."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


class CouncilRefused(RuntimeError):
    """A council input this module refuses; `code` names the rule."""

    def __init__(self, code, detail="", **extra):
        self.code = code
        self.detail = detail
        self.extra = extra
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _refuse(code, detail, **extra):
    raise CouncilRefused(code, detail, **extra)


def http_post_json(url, headers, body, timeout_s=DEFAULT_TIMEOUT_S, opener=None):
    """The one provider call. A non-2xx reply is returned for the caller to
    judge; a timeout or a transport error is a ProviderFailure."""
    data = body if isinstance(body, (bytes, bytearray)) else \
        json.dumps(body, sort_keys=True).encode("utf-8")
    request = urllib.request.Request(url, data=bytes(data),
                                     headers=dict(headers or {}),
                                     method="POST")
    opener = opener or urllib.request.build_opener()
    try:
        with opener.open(request, timeout=timeout_s) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (socket.timeout, TimeoutError) as exc:
        raise ProviderFailure(COUNCIL_PROVIDER_FAILED,
                              "timeout after %ss: %s" % (timeout_s, exc))
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderFailure(COUNCIL_PROVIDER_FAILED,
                              "transport error: %s" % exc)


def _check_text(value, name, code=COUNCIL_CASE_REFUSED):
    if not isinstance(value, str) or not value.strip():
        _refuse(code, "%s is a non-empty string" % name)
    return value.strip()


def _is_hash(value):
    return isinstance(value, str) and len(value) == 64 and \
        all(ch in "0123456789abcdef" for ch in value.lower())


def _hash(value, name):
    if not _is_hash(value):
        _refuse(COUNCIL_CASE_REFUSED,
                "%s is a 64-hex artifact hash, found %r" % (name, value))
    return value.lower()


def _foreign(payload, allowed, name, code):
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        _refuse(code, "%s carries a field this rule does not know: %s"
                % (name, unknown), fields=unknown)


def _reviewer(spec):
    if not isinstance(spec, dict):
        _refuse(COUNCIL_CASE_REFUSED, "a reviewer is an object")
    _foreign(spec, _REVIEWER_FIELDS, "reviewer", COUNCIL_CASE_REFUSED)
    rid = _check_text(spec.get("id"), "reviewer.id")
    family = _check_text(spec.get("family"), "reviewer.family")
    model = _check_text(spec.get("model"), "reviewer.model")
    route = _check_text(spec.get("route"), "reviewer.route")
    chain = spec.get("chain")
    if not isinstance(chain, list) or not all(isinstance(x, str) and x.strip()
                                              for x in chain):
        _refuse(COUNCIL_CASE_REFUSED,
                "reviewer.chain is a list of route legs")
    return {"id": rid, "family": family, "model": model, "route": route,
            "chain": list(chain)}


def _case(document):
    if not isinstance(document, dict):
        _refuse(COUNCIL_CASE_REFUSED,
                "a case is an object, found %s" % type(document).__name__)
    _foreign(document, _CASE_FIELDS, "case", COUNCIL_CASE_REFUSED)
    artifact = document.get("artifact")
    if not isinstance(artifact, dict):
        _refuse(COUNCIL_CASE_REFUSED, "a case names its artifact")
    kind = artifact.get("kind")
    if kind not in ("plan", "code"):
        _refuse(COUNCIL_CASE_REFUSED, "artifact.kind is plan or code")
    tier = artifact.get("tier")
    if tier not in REVIEWERS:
        _refuse(COUNCIL_CASE_REFUSED, "artifact.tier is one of %s"
                % list(REVIEWERS))
    sha = _hash(artifact.get("sha256"), "artifact.sha256")
    author = document.get("author")
    if not isinstance(author, dict):
        _refuse(COUNCIL_CASE_REFUSED, "a case names the author it excludes")
    author = {"id": _check_text(author.get("id"), "author.id"),
              "family": _check_text(author.get("family"), "author.family")}
    reviewers = document.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        _refuse(COUNCIL_CASE_REFUSED, "a case names its reviewers")
    pool = [_reviewer(spec) for spec in reviewers]
    ids = [spec["id"] for spec in pool]
    if len(set(ids)) != len(ids):
        _refuse(COUNCIL_CASE_REFUSED, "two reviewers share an id")
    for spec in pool:
        if spec["id"] == author["id"]:
            _refuse(COUNCIL_AUTHOR_REVIEWER,
                    "the author %r is excluded from the pool" % spec["id"])
    if len(pool) < REVIEWERS[tier]:
        _refuse(COUNCIL_CASE_REFUSED,
                "%s needs %d reviewers, the case has %d"
                % (tier, REVIEWERS[tier], len(pool)))
    if tier == "T1" and pool[0]["family"] == author["family"]:
        _refuse(COUNCIL_AUTHOR_REVIEWER,
                "a T1 disproof comes from another family than the author")
    chair = document.get("chair")
    if CHAIR[tier]:
        if not isinstance(chair, dict):
            _refuse(COUNCIL_CASE_REFUSED, "%s names its chair" % tier)
        _foreign(chair, _REVIEWER_FIELDS, "chair", COUNCIL_CASE_REFUSED)
        chair = _reviewer(chair)
    else:
        chair = None
    contradiction = document.get("contradiction")
    if not isinstance(contradiction, dict):
        _refuse(COUNCIL_CASE_REFUSED,
                "a packet carries one seeded contradiction")
    contradiction = {
        "id": _check_text(contradiction.get("id"), "contradiction.id"),
        "statement": _check_text(contradiction.get("statement"),
                                 "contradiction.statement"),
    }
    packet_text = _check_text(document.get("packet_text"), "packet_text")
    rounds = document.get("rounds")
    if not isinstance(rounds, list):
        _refuse(COUNCIL_CASE_REFUSED, "rounds is a list")
    clean_rounds = []
    for index, doc in enumerate(rounds):
        if not isinstance(doc, dict):
            _refuse(COUNCIL_CASE_REFUSED, "round %d is an object" % index)
        _foreign(doc, {"artifact_sha256", "replies"}, "round",
                 COUNCIL_CASE_REFUSED)
        replies = doc.get("replies")
        if not isinstance(replies, dict):
            _refuse(COUNCIL_CASE_REFUSED,
                    "round %d names its replies by reviewer id" % index)
        clean_rounds.append({"artifact_sha256":
                             _hash(doc.get("artifact_sha256"),
                                   "round.artifact_sha256"),
                             "replies": replies})
    final = document.get("final_artifact_sha256")
    if final is not None:
        final = _hash(final, "final_artifact_sha256")
    return {"schema": document.get("schema") or "bvh.council.case/1",
            "case_id": document.get("case_id") or "unnamed",
            "synthesized": bool(document.get("synthesized")),
            "artifact": {"kind": kind, "tier": tier, "sha256": sha},
            "author": author, "reviewers": pool, "chair": chair,
            "contradiction": contradiction, "packet_text": packet_text,
            "rounds": clean_rounds, "final_artifact_sha256": final,
            "chair_reply": document.get("chair_reply"),
            "chair_summary": document.get("chair_summary"),
            "extra_reply": document.get("extra_reply")}


def build_packet(case, reviewer_id, round_no, artifact_sha256):
    """The blind packet: artifact, tier, round, one seeded contradiction. No
    author, no reviewer list, no earlier verdict."""
    return {
        "schema": "bvh.council.packet/1",
        "reviewer_id": reviewer_id,
        "round_no": round_no,
        "artifact": {"kind": case["artifact"]["kind"],
                     "tier": case["artifact"]["tier"],
                     "sha256": artifact_sha256},
        "text": case["packet_text"],
        "contradiction": dict(case["contradiction"]),
    }


def _finding(finding):
    if not isinstance(finding, dict):
        _refuse(COUNCIL_REPLY_MALFORMED,
                "a finding is an object, found %s" % type(finding).__name__)
    _foreign(finding, _FINDING_FIELDS, "finding", COUNCIL_REPLY_MALFORMED)
    severity = finding.get("severity")
    if severity not in SEVERITIES:
        _refuse(COUNCIL_REPLY_MALFORMED,
                "finding.severity is one of %s" % list(SEVERITIES))
    claim = falsifier.validate_finding(finding)
    return {"id": _check_text(finding.get("id"), "finding.id",
                              COUNCIL_REPLY_MALFORMED),
            "class": _check_text(finding.get("class"), "finding.class",
                                 COUNCIL_REPLY_MALFORMED),
            "severity": severity, "claim": claim["claim"]}


def _review(reply, packet, spec):
    """One reply to one packet: a valid verdict, a VOID, or a malformed refusal."""
    _foreign(reply, _REPLY_FIELDS, "reply", COUNCIL_REPLY_MALFORMED)
    reviewer_id = reply.get("reviewer_id")
    if reviewer_id != spec["id"]:
        _refuse(COUNCIL_REPLY_MALFORMED,
                "the reply names %r, the call was for %r"
                % (reviewer_id, spec["id"]))
    sha = reply.get("artifact_sha256")
    if sha is None:
        _refuse(COUNCIL_VERDICT_REFUSED,
                "a verdict without the artifact hash is no verdict")
    if not _is_hash(sha) or sha.lower() != packet["artifact"]["sha256"]:
        _refuse(COUNCIL_VERDICT_HASH_MISMATCH,
                "the verdict is for %r, the packet is %r"
                % (sha, packet["artifact"]["sha256"]))
    if reply.get("contradiction") != packet["contradiction"]["id"]:
        _refuse(COUNCIL_CONTRADICTION_MISSING,
                "the verdict misses the packet's seeded contradiction %r"
                % packet["contradiction"]["id"])
    verdict = reply.get("verdict")
    if verdict not in REVIEW_VERDICTS:
        _refuse(COUNCIL_REPLY_MALFORMED,
                "verdict is one of %s, found %r"
                % (list(REVIEW_VERDICTS), verdict))
    model = reply.get("model")
    route = reply.get("route")
    if not isinstance(model, str) or model not in spec["chain"]:
        _refuse(COUNCIL_OFF_CHAIN,
                "model %r is not in the reviewer's route chain %s"
                % (model, spec["chain"]))
    if not isinstance(route, str) or not route.strip():
        _refuse(COUNCIL_OFF_CHAIN, "route is a non-empty string")
    findings = reply.get("findings")
    if not isinstance(findings, list):
        _refuse(COUNCIL_REPLY_MALFORMED, "findings is a list")
    return {"reviewer_id": spec["id"], "family": spec["family"],
            "verdict": verdict, "model": model, "route": route,
            "findings": [_finding(item) for item in findings]}


def _reply(call, round_no, packet, spec, opener):
    """Call one provider and judge the shape. Never returns a verdict for a
    failure: the caller records it as a failure row."""
    body = {"call": call, "reviewer_id": spec["id"], "round_no": round_no,
            "packet": packet}
    headers = {"Content-Type": "application/json"}
    try:
        status, raw = http_post_json(DEFAULT_URL, headers, body,
                                     DEFAULT_TIMEOUT_S, opener)
    except ProviderFailure as exc:
        return "failure", {"reviewer_id": spec["id"], "code": exc.code,
                           "detail": exc.detail}
    if not 200 <= status < 300:
        return "failure", {"reviewer_id": spec["id"],
                           "code": COUNCIL_PROVIDER_FAILED,
                           "detail": "status %s" % status}
    try:
        reply = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "failure", {"reviewer_id": spec["id"],
                           "code": COUNCIL_REPLY_MALFORMED,
                           "detail": "the body is not JSON"}
    if not isinstance(reply, dict):
        return "failure", {"reviewer_id": spec["id"],
                           "code": COUNCIL_REPLY_MALFORMED,
                           "detail": "the body is not an object"}
    try:
        return "verdict", _review(reply, packet, spec)
    except CouncilRefused as exc:
        if exc.code in (COUNCIL_REPLY_MALFORMED,):
            return "failure", {"reviewer_id": spec["id"], "code": exc.code,
                               "detail": exc.detail}
        return "void", {"reviewer_id": spec["id"], "code": exc.code,
                        "detail": exc.detail}
    except falsifier.ClaimRefused as exc:
        return "void", {"reviewer_id": spec["id"], "code": exc.code,
                        "detail": exc.detail}


def _evaluate(round_no, artifact_sha256, results, tier):
    verdicts = [item for kind, item in results if kind == "verdict"]
    voids = [item for kind, item in results if kind == "void"]
    failures = [item for kind, item in results if kind == "failure"]
    families = sorted({item["family"] for item in verdicts})
    need = REVIEWERS[tier]
    clean = (len(verdicts) == need and
             len(families) >= MIN_FAMILIES[tier] and
             all(item["verdict"] == "PASS" for item in verdicts) and
             not any(item["findings"] for item in verdicts))
    if clean:
        round_verdict = "PASS"
    elif verdicts and any(item["verdict"] == "FAIL" for item in verdicts):
        round_verdict = "FAIL"
    elif verdicts:
        round_verdict = "FAIL"
    else:
        round_verdict = "VOID"
    return {"round_no": round_no, "artifact_sha256": artifact_sha256,
            "reviewers": [item["reviewer_id"] for kind, item in results],
            "verdicts": verdicts, "void": voids, "failures": failures,
            "families": families, "clean": clean,
            "round_verdict": round_verdict}


def _blocker_classes(round_record):
    return {finding["class"] for verdict in round_record["verdicts"]
            for finding in verdict["findings"]
            if finding["severity"] == "blocker"}


class RecordedOpener:
    """A recorded transport: the same `http_post_json` path, no network.

    `replies` maps `(round_no, reviewer_id)` to a list of recorded replies, so
    a repeat can be recorded as a second item. A reply is one of
    `{"type": "review", "review": {...}}`, `{"type": "timeout"}`,
    `{"type": "status", "status": 500, "body": "..."}` or
    `{"type": "malformed", "body": "not json"}`.
    """

    def __init__(self, replies):
        self.calls = []
        self._replies = {key: list(value) for key, value in replies.items()}

    def open(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        key = (body.get("call"), body.get("round_no"), body["reviewer_id"])
        self.calls.append(key)
        queue = self._replies.get(key)
        if not queue:
            raise urllib.error.URLError("no recorded reply for %r" % (key,))
        item = queue.pop(0)
        kind = item.get("type", "review")
        if kind == "timeout":
            raise socket.timeout("recorded timeout")
        if kind == "status":
            return _RecordedReply(item.get("status", 500),
                                  str(item.get("body", "")).encode())
        if kind == "malformed":
            return _RecordedReply(200, str(item.get("body", "not json")).encode())
        return _RecordedReply(200, json.dumps(item["review"]).encode())


class _RecordedReply:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_RUNNER = object()


def record_round(authority, ledger, conn, plan_id, round_no, artifact_sha256,
                 verdict, reviewer_count):
    """The one row writer. Only the runner's own authority passes.

    The limit is stated in the step report: under one login another process can
    call `Ledger.record_plan_round` directly. This gate is the module's rule,
    not an OS wall.
    """
    if authority is not _RUNNER:
        _refuse(COUNCIL_ROW_REFUSED,
                "a verdict row is written by the runner, not by %r"
                % (authority,))
    if verdict not in VERDICTS:
        _refuse(COUNCIL_ROW_REFUSED,
                "%r is not a council verdict" % (verdict,))
    round_id = "round:%s:%d" % (plan_id, round_no)
    return ledger.record_plan_round(conn, round_id, plan_id, round_no,
                                    artifact_sha256, verdict, reviewer_count)


class _Rows:
    """A plan's rows, written only through the runner's authority."""

    def __init__(self, ledger, conn, plan_id):
        self.ledger = ledger
        self.conn = conn
        self.plan_id = plan_id
        self.written = []

    def write(self, round_no, artifact_sha256, verdict, reviewer_count):
        answer = record_round(_RUNNER, self.ledger, self.conn, self.plan_id,
                              round_no, artifact_sha256, verdict,
                              reviewer_count)
        self.written.append((round_no, artifact_sha256, verdict,
                             reviewer_count))
        return answer


def run_case(document, opener, rows=None):
    """One council over a recorded case. Returns the record; writes plan rows
    only when `rows` is a runner's writer."""
    case = _case(document)
    tier = case["artifact"]["tier"]
    cap = ROUND_CAP[tier]
    need = REVIEWERS[tier]
    pool = case["reviewers"][:need]
    calls = 0
    rounds = []
    valid_total = 0
    clean = False
    action = "NONE"
    last_classes = None
    if tier == "T0":
        return {"schema": "bvh.council.record/1",
                "case_id": case["case_id"],
                "synthesized": case["synthesized"],
                "artifact": dict(case["artifact"]), "rounds": [],
                "rounds_run": 0, "calls": 0, "extra_read": None, "chair": None,
                "open_findings": [], "action": "NONE", "verdict": "PASS",
                "council": "none", "converged": True, "holds_approval": False,
                "approval_effect": "none"}
    for index in range(min(cap, len(case["rounds"]))):
        round_doc = case["rounds"][index]
        round_no = len(rounds) + 1
        sha = round_doc["artifact_sha256"]
        results = []
        for spec in pool:
            packet = build_packet(case, spec["id"], round_no, sha)
            kind, item = _reply("review", round_no, packet, spec, opener)
            calls += 1
            results.append((kind, item))
        record = _evaluate(round_no, sha, results, tier)
        rounds.append(record)
        valid_total += len(record["verdicts"])
        if rows is not None and case["artifact"]["kind"] == "plan":
            rows.write(round_no, sha, record["round_verdict"],
                       len(record["verdicts"]))
        if record["clean"]:
            clean = True
            break
        classes = _blocker_classes(record)
        if last_classes is not None and classes and classes == last_classes:
            action = "REDESIGN" if case["artifact"]["kind"] == "plan" else "ADVICE"
            break
        last_classes = classes or None
    final_sha = case["final_artifact_sha256"] or \
        (rounds[-1]["artifact_sha256"] if rounds else case["artifact"]["sha256"])
    extra = None
    read_hashes = {record["artifact_sha256"] for record in rounds}
    if not clean and cap and len(rounds) == cap and final_sha not in read_hashes:
        spec = pool[0]
        packet = build_packet(case, spec["id"], len(rounds), final_sha)
        kind, item = _reply("extra", len(rounds), packet, spec, opener)
        calls += 1
        extra = {"artifact_sha256": final_sha, "reviewer_id": spec["id"],
                 "kind": kind, "result": item}
    chair_record = None
    chair_ok = True
    if CHAIR[tier] and case["chair"] is not None:
        packet = build_packet(case, case["chair"]["id"], 0, final_sha)
        kind, item = _reply("chair", 0, packet, case["chair"], opener)
        calls += 1
        if kind == "verdict":
            chair_record = _chair_from(case, item, final_sha)
            if "failure" in chair_record:
                chair_ok = False
        else:
            chair_ok = False
            chair_record = {"reviewer_id": case["chair"]["id"],
                            "failure": item}
    if clean and chair_ok:
        verdict = "PASS"
    elif valid_total:
        verdict = "NOT CONVERGED"
    else:
        verdict = "VOID"
    open_findings = []
    seen = set()
    for record in rounds:
        for item in record["verdicts"]:
            for finding in item["findings"]:
                if finding["id"] in seen:
                    continue
                seen.add(finding["id"])
                open_findings.append(finding)
    if extra and extra["kind"] == "verdict":
        for finding in extra["result"]["findings"]:
            if finding["id"] in seen:
                continue
            seen.add(finding["id"])
            open_findings.append(finding)
    if rows is not None and case["artifact"]["kind"] == "plan" \
            and not clean and verdict == "NOT CONVERGED":
        rows.write(len(rounds) + 1, final_sha, "NOT CONVERGED", valid_total)
    out = {"schema": "bvh.council.record/1",
           "case_id": case["case_id"],
           "synthesized": case["synthesized"],
           "artifact": dict(case["artifact"]),
           "rounds": rounds,
           "rounds_run": len(rounds),
           "calls": calls,
           "extra_read": extra,
           "chair": chair_record,
           "open_findings": open_findings,
           "action": action,
           "verdict": verdict,
           "converged": verdict == "PASS",
           "holds_approval": False,
           "approval_effect": "none"}
    return out


def _chair_from(case, item, final_sha):
    """The chair's summary and dissent from the recorded chair reply."""
    reply = case.get("chair_summary")
    if not isinstance(reply, dict):
        return {"reviewer_id": item["reviewer_id"], "family": item["family"],
                "model": item["model"], "route": item["route"],
                "summary": "", "dissent": [],
                "failure": {"code": COUNCIL_REPLY_MALFORMED,
                            "detail": "the case records no chair reply"}}
    summary = reply.get("summary")
    dissent = reply.get("dissent")
    if not isinstance(summary, str) or not summary.strip() or \
            not isinstance(dissent, list):
        return {"reviewer_id": item["reviewer_id"], "family": item["family"],
                "model": item["model"], "route": item["route"],
                "summary": "", "dissent": [],
                "failure": {"code": COUNCIL_REPLY_MALFORMED,
                            "detail": "summary or dissent is malformed"}}
    return {"reviewer_id": item["reviewer_id"], "family": item["family"],
            "model": item["model"], "route": item["route"],
            "summary": summary.strip(), "dissent": dissent,
            "artifact_sha256": final_sha}


def _expect(document, record):
    """A replayed case must state what its own replay shows. The runner counts
    its rounds and calls; a disagreement is a typed refusal, so a case cannot
    pass by trusting its own number or by leaving the check out."""
    expected = document.get("expected")
    if not isinstance(expected, dict):
        _refuse(COUNCIL_REPLAY_MISMATCH,
                "a replayed case states the numbers its replay must show")
    known = {"rounds": record["rounds_run"], "calls": record["calls"],
             "verdict": record["verdict"], "action": record["action"],
             "extra_read": record["extra_read"] is not None}
    unknown = sorted(set(expected) - set(known))
    if unknown:
        _refuse(COUNCIL_REPLAY_MISMATCH,
                "the case expects fields this runner does not check: %s"
                % unknown)
    for name, actual in known.items():
        if name in expected and expected[name] != actual:
            _refuse(COUNCIL_REPLAY_MISMATCH,
                    "expected %s=%r, the replay shows %r"
                    % (name, expected[name], actual))


def check_reply(packet, reply, spec):
    """The shipped single-reply check: a verdict, or a typed refusal."""
    if not isinstance(packet, dict):
        _refuse(COUNCIL_PACKET_REFUSED, "a packet is an object")
    sha = packet.get("artifact")
    if not isinstance(sha, dict) or not _is_hash(sha.get("sha256")):
        _refuse(COUNCIL_PACKET_REFUSED,
                "a packet is bound to a 64-hex artifact hash")
    contradiction = packet.get("contradiction")
    if not isinstance(contradiction, dict) or \
            not isinstance(contradiction.get("id"), str):
        _refuse(COUNCIL_PACKET_REFUSED,
                "a packet carries one seeded contradiction")
    spec = _reviewer(spec)
    if not isinstance(reply, dict):
        _refuse(COUNCIL_REPLY_MALFORMED, "a reply is an object")
    return _review(reply, packet, spec)


def _read(path, kind="json-object", name="input"):
    source = gate_base.Source(name, str(path), kind=kind)
    row = gate_base.read_one(source)
    if not row.ok:
        _refuse(COUNCIL_CASE_REFUSED, row.detail or row.code,
                input_code=row.code)
    return row.payload


def _open_rows(db_path, plan_id):
    import state_schema
    from ledger import Ledger
    conn = state_schema.open_control(db_path, create=False)
    led = Ledger(conn=conn)
    return led, conn, _Rows(led, conn, plan_id)


def _fuzz(seed, count):
    rng = random.Random(seed)
    steps = 0
    families = ["family-a", "family-b", "family-c"]
    for _ in range(count):
        tier = rng.choice(["T1", "T2", "T3"])
        need = REVIEWERS[tier]
        pool = [{"id": "r%d" % i,
                 "family": families[(i + 1) % len(families)],
                 "model": "model-%d" % i, "route": "primary",
                 "chain": ["model-%d" % i]}
                for i in range(need)]
        contradiction = {"id": "cx-1", "statement": "invented planted line"}
        rounds = []
        for r in range(ROUND_CAP[tier]):
            replies = {}
            for spec in pool:
                roll = rng.random()
                if roll < 0.2:
                    replies[spec["id"]] = {"type": "timeout"}
                elif roll < 0.3:
                    replies[spec["id"]] = {"type": "malformed"}
                else:
                    findings = []
                    if rng.random() < 0.4:
                        findings = [{"id": "f-%s-%d" % (spec["id"], r),
                                     "class": rng.choice(["tests", "gates"]),
                                     "severity": rng.choice(["blocker", "note"]),
                                     "claim": {"kind": "root_cause",
                                               "text": "a defect",
                                               "falsifier": "run the seed and show it green"}}]
                    replies[spec["id"]] = {"type": "review", "review": {
                        "reviewer_id": spec["id"],
                        "artifact_sha256": "a" * 64,
                        "verdict": rng.choice(["PASS", "FAIL"]),
                        "findings": findings,
                        "contradiction": contradiction["id"],
                        "model": spec["model"], "route": "primary"}}
                    if rng.random() < 0.1:
                        replies[spec["id"]]["review"]["surprise"] = True
            rounds.append({"artifact_sha256": "a" * 64, "replies": replies})
        final = rng.choice(["a" * 64, "b" * 64])
        case = {"schema": "bvh.council.case/1",
                "case_id": "fuzz-%d" % rng.random(), "synthesized": True,
                "artifact": {"kind": rng.choice(["plan", "code"]), "tier": tier,
                             "sha256": "a" * 64},
                "author": {"id": "author", "family": "family-a"},
                "reviewers": pool,
                "chair": {"id": "chair", "family": "family-c",
                          "model": "chair-model", "route": "primary",
                          "chain": ["chair-model"]} if CHAIR[tier] else None,
                "contradiction": contradiction, "packet_text": "invented text",
                "rounds": rounds, "final_artifact_sha256": final}
        opener_replies = {("review", r + 1, spec["id"]):
                          [rounds[r]["replies"][spec["id"]]]
                          for r in range(len(rounds)) for spec in pool}
        if CHAIR[tier]:
            opener_replies[("chair", 0, "chair")] = [{"type": "review", "review": {
                "reviewer_id": "chair", "artifact_sha256": final,
                "verdict": "PASS", "findings": [],
                "contradiction": contradiction["id"],
                "model": "chair-model", "route": "primary"}}]
            case["chair_reply"] = opener_replies[("chair", 0, "chair")][0]
            case["chair_summary"] = {"summary": "invented summary",
                                     "dissent": []}
        opener_replies[("extra", len(rounds), pool[0]["id"])] = [
            {"type": "review", "review": {
                "reviewer_id": pool[0]["id"], "artifact_sha256": final,
                "verdict": "PASS", "findings": [],
                "contradiction": contradiction["id"],
                "model": pool[0]["model"], "route": "primary"}}]
        case["extra_reply"] = opener_replies[
            ("extra", len(rounds), pool[0]["id"])][0]
        opener = RecordedOpener(opener_replies)
        steps += 1
        record = run_case(case, opener)
        assert record["calls"] == len(opener.calls), (record["calls"], opener.calls)
        assert record["rounds_run"] <= ROUND_CAP[tier], record
        assert record["verdict"] in VERDICTS, record
        assert record["holds_approval"] is False
        assert record["approval_effect"] == "none"
        for round_record in record["rounds"]:
            assert len(round_record["families"]) == \
                len(set(round_record["families"]))
            for item in round_record["verdicts"]:
                assert item["findings"] is not None
            for item in round_record["failures"] + round_record["void"]:
                assert "verdict" not in item
        if record["extra_read"]:
            assert record["rounds_run"] == ROUND_CAP[tier]
            seen_extra = False
            for call in opener.calls:
                if call[0] == "extra":
                    seen_extra = True
                    continue
                if seen_extra:
                    assert call[0] == "chair", call
        steps += 1
        again = run_case(case, RecordedOpener(opener_replies))
        assert {k: again[k] for k in ("verdict", "rounds_run", "open_findings",
                                      "action", "extra_read")} == \
            {k: record[k] for k in ("verdict", "rounds_run", "open_findings",
                                    "action", "extra_read")}, "not repeatable"
    # unreadable input: a case file that is not there is a typed refusal
    steps += 1
    try:
        _read("no-such-dir/no-such-case.json", name="case")
    except CouncilRefused as exc:
        assert exc.code == COUNCIL_CASE_REFUSED, exc.code
    else:
        raise AssertionError("a missing case was read as empty")
    return {"ok": True, "seed": seed, "count": count, "steps": steps}


def _print(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="council.py")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--packet", required=True)
    check.add_argument("--reply", required=True)
    check.add_argument("--reviewer", default=None,
                       help="a reviewer spec JSON; defaults to the reply's id")
    replay = sub.add_parser("replay")
    replay.add_argument("--case", required=True)
    replay.add_argument("--db", default=None)
    replay.add_argument("--plan-id", default=None)
    fuzz = sub.add_parser("fuzz")
    fuzz.add_argument("--seed", type=int, required=True)
    fuzz.add_argument("--count", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            packet = _read(args.packet, name="packet")
            reply = _read(args.reply, name="reply")
            spec = _read(args.reviewer, name="reviewer") if args.reviewer \
                else {"id": reply.get("reviewer_id"), "family": "family-a",
                      "model": reply.get("model"), "route": "primary",
                      "chain": [reply.get("model")]}
            answer = check_reply(packet, reply, spec)
            _print({"ok": True, "verdict": answer})
            return 0
        if args.command == "replay":
            document = _read(args.case, name="case")
            rows = None
            if args.db:
                if not args.plan_id:
                    _refuse(COUNCIL_CASE_REFUSED,
                            "--db needs --plan-id")
                ledger, conn, rows = _open_rows(args.db, args.plan_id)
            record = run_case(document, RecordedOpener(_recorded(args.case)),
                              rows=rows)
            _expect(document, record)
            _print(record)
            return 0
        _print(_fuzz(args.seed, args.count))
        return 0
    except (CouncilRefused, falsifier.ClaimRefused) as exc:
        _print({"refused": exc.code, "code": exc.code, "detail": exc.detail})
        return 2
    except (ValueError, TypeError, KeyError, OSError) as exc:
        _print({"refused": COUNCIL_CASE_REFUSED,
                "code": COUNCIL_CASE_REFUSED,
                "detail": "%s: %s" % (type(exc).__name__, exc)})
        return 2


def _recorded(case_path):
    """Build the recorded opener's reply map from the case document on disk."""
    document = json.loads(Path(case_path).read_text(encoding="utf-8"))
    replies = {}
    for index, round_doc in enumerate(document.get("rounds") or ()):
        for reviewer_id, item in (round_doc.get("replies") or {}).items():
            replies[("review", index + 1, reviewer_id)] = [item]
    chair = document.get("chair")
    if isinstance(chair, dict) and document.get("chair_reply"):
        replies[("chair", 0, chair.get("id"))] = [document["chair_reply"]]
    if document.get("extra_reply"):
        reviewers = document.get("reviewers") or [{}]
        replies[("extra", len(document.get("rounds") or ()),
                 reviewers[0].get("id"))] = [document["extra_reply"]]
    return replies


if __name__ == "__main__":
    sys.exit(main())
