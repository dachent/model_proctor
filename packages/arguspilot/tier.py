"""tier.py — the materiality tier at admission and recomputed at merge (COU-1).

The rule is the 3.3 table (`design/HARNESS_V3_PLAN.md:265-274`): tier is the
highest row hit, an unknown value is T3 for that row, and it is computed at
admission and recomputed at merge from the actual diff. An under-declared plan
is re-tiered T3 (S8 row; 5.1 R9 row). A diff that cannot be read or parsed is
never a low tier: it is T3 with `unread`, because a gate that cannot see the
change cannot say it is small.

Inputs are read through `core/gate_base.py`, so empty, missing, unreadable and
wrongly shaped files are counted, never guessed. Refusal codes are this
module's own (sprint ruling R-S2-3); `interfaces.CODES` is not extended.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/tier.py admission --declared T1 --declaration d.json
  python packages/arguspilot/tier.py merge --declared T1 --diff diff.json
  python packages/arguspilot/tier.py fuzz --seed 7 --count 40
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
for _path in (str(_REPO / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gate_base  # noqa: E402

CONTROLS = (
    "cou-1-input-refused",
    "cou-1-foreign-field-refused",
)

TIERS = ("T0", "T1", "T2", "T3")
TIER_RANK = {tier: rank for rank, tier in enumerate(TIERS)}
#: What a tier asks of a council. Here, not in council.py: the approval path
#: needs these numbers and must not import the council (COU-4).
REVIEWERS = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
ROUND_CAP = {"T0": 0, "T1": 1, "T2": 1, "T3": 2}

TIER_INPUT_EMPTY = "tier_input_empty"
TIER_INPUT_MISSING = "tier_input_missing"
TIER_INPUT_UNREADABLE = "tier_input_unreadable"
TIER_INPUT_SHAPE = "tier_input_shape"
TIER_DECLARATION_REFUSED = "tier_declaration_refused"
TIER_DIFF_UNREADABLE = "tier_diff_unreadable"
TIER_ARGUMENT = "tier_argument_refused"

_INPUT_CODES = {
    "input_empty": TIER_INPUT_EMPTY,
    "input_missing": TIER_INPUT_MISSING,
    "input_unreadable": TIER_INPUT_UNREADABLE,
    "input_shape": TIER_INPUT_SHAPE,
    "input_unknown_kind": TIER_INPUT_SHAPE,
    "inputs_none": TIER_INPUT_MISSING,
    "inputs_incomplete": TIER_INPUT_UNREADABLE,
}

BLAST_RADIUS = {
    "session_scratch": "T0",
    "own_branch": "T1",
    "repo_code": "T1",
    "main": "T2",
    "multi_repo": "T2",
    "shared_config": "T2",
    "gates": "T3",
    "hooks": "T3",
    "tests": "T3",
    "fixtures": "T3",
    "baselines": "T3",
    "ci_files": "T3",
    "merge_bar": "T3",
    "closure": "T3",
    "identity": "T3",
    "grants": "T3",
    "rule_register": "T3",
}

DATA = {
    "none": "T0",
    "fixtures": "T0",
    "repo_code": "T1",
    "shared_drive": "T2",
    "cloud_write": "T3",
    "number_producing": "T3",
    "evidence_deletion": "T3",
}

UNDO = {
    "<=0.25": "T0",
    "<=2": "T1",
    "<=8": "T2",
    ">8": "T3",
    "not_undoable": "T3",
}

_ROWS = (("blast_radius", BLAST_RADIUS), ("data", DATA),
         ("undo_hours", UNDO))

# The T3 path classes of the 3.3 table, one ordered table. A project config may
# APPEND rows (a project can add a class it considers T3); nothing may remove or
# replace a row, so a config can never shorten the table into a lower tier.
PATH_CLASSES = (
    ("T3", r"(^|/)\.github/"),
    ("T3", r"(^|/)ci(/|$)"),
    ("T3", r"(^|/)workflows?/"),
    ("T3", r"(^|/)gates?(/|$)"),
    ("T3", r"(^|/)hooks?(/|$)"),
    ("T3", r"(^|/)tests?/"),
    ("T3", r"(^|/)test_[^/]*\.py$"),
    ("T3", r"_test\.py$"),
    ("T3", r"(^|/)fixtures?/"),
    ("T3", r"(^|/)baselines?(/|$)"),
    ("T3", r"(^|/)baseline\.json$"),
    ("T3", r"(^|/)controls?/"),
    ("T3", r"(^|/)policy/"),
    ("T3", r"(^|/)AGENTS\.md$"),
    ("T3", r"(^|/)CLAUDE\.md$"),
    ("T3", r"(^|/)merge_bar"),
    ("T3", r"(^|/)closure"),
    ("T3", r"(^|/)identity"),
    ("T3", r"(^|/)grants?"),
    ("T3", r"(^|/)rule[-_]register"),
    ("T3", r"(^|/)scripts/install"),
    ("T3", r"(^|/)bitbucket-pipelines\.ya?ml$"),
    ("T3", r"(^|/)azure-pipelines\.ya?ml$"),
    ("T3", r"(^|/)\.gitlab-ci\.ya?ml$"),
    ("T3", r"(^|/)\.pre-commit-config\.ya?ml$"),
    ("T3", r"(^|/)conftest\.py$"),
    ("T3", r"(^|/)gate_[^/]*\.py$"),
    ("T3", r"(^|/)[^/]*_gate\.py$"),
    ("T3", r"(^|/)bar/"),
    ("T3", r"(^|/)\.gitattributes$"),
    ("T2", r"(^|/)integration/"),
    ("T2", r"(^|/)versions\.lock\.json$"),
    ("T2", r"(^|/)pyproject\.toml$"),
    ("T2", r"(^|/)setup\.cfg$"),
    ("T2", r"(^|/)shared/"),
    ("T0", r"^scratch/"),
    ("T0", r"^tmp/"),
    ("T0", r"^session/"),
)

_DECLARATION_FIELDS = ("blast_radius", "data", "undo_hours")
_DIFF_FIELDS = ("paths", "data", "undo_hours")


class TierRefused(RuntimeError):
    """A tier input this module refuses; `code` names the rule."""

    def __init__(self, code, detail="", **extra):
        self.code = code
        self.detail = detail
        self.extra = extra
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _refuse(code, detail, **extra):
    raise TierRefused(code, detail, **extra)


def _check_declared(declared):
    if declared not in TIERS:
        _refuse(TIER_ARGUMENT, "%r is not one of %s" % (declared, list(TIERS)))


def _row_tier(value, table, name, reasons):
    tier = table.get(value)
    if tier is None:
        reasons.append("%s: %r is unknown -> T3" % (name, value))
        return "T3"
    return tier


def _highest(rows, reasons):
    tier = max((rows[name] for name, _ in _ROWS), key=TIER_RANK.__getitem__)
    return tier


def _result(rows, declared, reasons, *, retiered, unread=False, code=None,
            input_code=None, stated=()):
    computed = _highest(rows, reasons)
    tier = max((declared, computed), key=TIER_RANK.__getitem__)
    if TIER_RANK[computed] > TIER_RANK[declared]:
        tier = "T3"
        retiered = True
        reasons = reasons + [
            "under-declared: the rows hit %s, the plan declared %s -> T3"
            % (computed, declared)]
    out = {
        "schema": "bvh.tier.result/1",
        "tier": tier,
        "declared": declared,
        "computed": computed,
        "rows": rows,
        "retiered": retiered,
        "reasons": reasons,
        "unread": unread,
        # the path rows are derived from the diff; data and undo cost are
        # stated by the caller, not read out of the diff
        "derived": ["blast_radius"],
        "stated": sorted(stated),
    }
    if code:
        out["code"] = code
    if input_code:
        out["input_code"] = input_code
    return out


def _foreign(payload, allowed, name, code):
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        _refuse(code, "%s carries a field this rule does not know: %s"
                % (name, unknown), fields=unknown)


def _declaration_rows(declaration):
    if not isinstance(declaration, dict):
        _refuse(TIER_DECLARATION_REFUSED,
                "a declaration is an object, found %s"
                % type(declaration).__name__)
    _foreign(declaration, _DECLARATION_FIELDS, "declaration",
             TIER_DECLARATION_REFUSED)
    reasons = []
    rows = {}
    for name, table in _ROWS:
        if name not in declaration:
            reasons.append("%s: absent -> T3" % name)
            rows[name] = "T3"
            continue
        value = declaration[name]
        if not isinstance(value, str):
            _refuse(TIER_DECLARATION_REFUSED,
                    "%s is a string, found %s" % (name, type(value).__name__))
        rows[name] = _row_tier(value, table, name, reasons)
    return rows, reasons


def _load_repo_classes():
    """The classes only this repository needs, from a shipped extension file."""
    path = _HERE / "path_classes_repo.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    out = []
    for item in document.get("classes") or ():
        if isinstance(item, dict) and item.get("tier") in TIERS and \
                isinstance(item.get("pattern"), str) and item["pattern"]:
            out.append((item["tier"], item["pattern"]))
    return tuple(out)


REPO_PATH_CLASSES = _load_repo_classes()
PATH_CLASSES_ALL = PATH_CLASSES + REPO_PATH_CLASSES


def path_classes(config=None):
    """The one path table, optionally extended by a project config.

    The config may append `{"extend": [{"tier": ..., "pattern": ...}]}`. A
    `replace` (or any attempt to state a shorter table) is refused: a project
    may tighten, never shorten or lower, the classes this module ships.
    """
    table = list(PATH_CLASSES_ALL)
    if config is None:
        return tuple(table)
    if not isinstance(config, dict):
        _refuse(TIER_DECLARATION_REFUSED,
                "a path-class config is an object, found %s"
                % type(config).__name__)
    if "replace" in config:
        _refuse(TIER_DECLARATION_REFUSED,
                "a project config extends the path classes; it never replaces "
                "or shortens them")
    unknown = sorted(set(config) - {"extend"})
    if unknown:
        _refuse(TIER_DECLARATION_REFUSED,
                "path-class config carries a field this rule does not know: %s"
                % unknown)
    for item in config.get("extend") or ():
        if not isinstance(item, dict) or set(item) != {"tier", "pattern"}:
            _refuse(TIER_DECLARATION_REFUSED,
                    "an extension is {tier, pattern}, found %r" % (item,))
        tier, pattern = item["tier"], item["pattern"]
        if tier not in TIERS or not isinstance(pattern, str) or not pattern:
            _refuse(TIER_DECLARATION_REFUSED,
                    "extension %r has no tier or no pattern" % (item,))
        try:
            re.compile(pattern)
        except re.error as exc:
            _refuse(TIER_DECLARATION_REFUSED,
                    "extension %r is not a pattern: %s" % (item, exc))
        table.append((tier, pattern))
    return tuple(table)


def _tier_for(rel, table):
    text = rel.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        return "unknown"
    if ".." in text.split("/"):
        return "unknown"
    best = None
    for tier, pattern in table:
        if re.search(pattern, text, re.IGNORECASE):
            if best is None or TIER_RANK[tier] > TIER_RANK[best]:
                best = tier
    return best


def _path_tier(rel, classes=None):
    """A config may raise a path's tier, never lower it: the shipped table's
    answer (and the default T1 of an unmatched path) is a floor."""
    base = _tier_for(rel, PATH_CLASSES_ALL) or "T1"
    extended = _tier_for(rel, classes or PATH_CLASSES_ALL) or "T1"
    if base == "unknown" or extended == "unknown":
        return "unknown"
    return base if TIER_RANK[base] >= TIER_RANK[extended] else extended


def _diff_rows(diff, classes=None):
    if not isinstance(diff, dict):
        _refuse(TIER_DIFF_UNREADABLE,
                "a diff is an object, found %s" % type(diff).__name__)
    _foreign(diff, _DIFF_FIELDS, "diff", TIER_DIFF_UNREADABLE)
    paths = diff.get("paths")
    reasons = []
    stated = []
    if not isinstance(paths, list) or not paths:
        reasons.append("paths: absent or empty -> T3")
        blast = "T3"
    else:
        blast = "T0"
        for rel in paths:
            if not isinstance(rel, str):
                return None, ["a path is text, found %s -> T3"
                              % type(rel).__name__], []
            hit = _path_tier(rel, classes)
            if hit == "unknown":
                reasons.append("path %r is outside the repository -> T3" % rel)
                hit = "T3"
            if TIER_RANK[hit] > TIER_RANK[blast]:
                blast = hit
    rows = {"blast_radius": blast}
    for name, table in _ROWS[1:]:
        if name not in diff:
            reasons.append("%s: absent from the diff -> T3" % name)
            rows[name] = "T3"
            continue
        stated.append(name)
        value = diff[name]
        if not isinstance(value, str):
            return None, ["%s is a string, found %s -> T3"
                          % (name, type(value).__name__)], []
        rows[name] = _row_tier(value, table, name, reasons)
    return rows, reasons, stated


def admission(declared, declaration):
    _check_declared(declared)
    rows, reasons = _declaration_rows(declaration)
    return _result(rows, declared, reasons, retiered=False)


def merge(declared, diff, classes=None):
    _check_declared(declared)
    rows, reasons, stated = _diff_rows(diff, classes)
    if rows is None:
        return _result({"blast_radius": "T3", "data": "T3", "undo_hours": "T3"},
                       declared, reasons, retiered=True, unread=True,
                       code=TIER_DIFF_UNREADABLE)
    return _result(rows, declared, reasons, retiered=False, stated=stated)


def _read(path, kind="json-object", name="input"):
    source = gate_base.Source(name, str(path), kind=kind)
    row = gate_base.read_one(source)
    if not row.ok:
        raise TierRefused(_INPUT_CODES.get(row.code, TIER_INPUT_UNREADABLE),
                          row.detail or row.code, input_code=row.code)
    return row.payload


def admission_path(declared, path):
    return admission(declared, _read(path, name="declaration"))


def merge_path(declared, path, classes=None):
    _check_declared(declared)
    stated = []
    try:
        diff = _read(path, name="diff")
        rows, reasons, stated = _diff_rows(diff, classes)
    except TierRefused as exc:
        if exc.code == TIER_DIFF_UNREADABLE:
            rows, reasons = None, ["diff: %s -> T3" % exc.detail]
        else:
            return _result({"blast_radius": "T3", "data": "T3",
                            "undo_hours": "T3"}, declared,
                           ["diff: %s -> T3" % exc.code], retiered=True,
                           unread=True, code=TIER_DIFF_UNREADABLE,
                           input_code=exc.extra.get("input_code"))
    if rows is None:
        return _result({"blast_radius": "T3", "data": "T3", "undo_hours": "T3"},
                       declared, reasons, retiered=True, unread=True,
                       code=TIER_DIFF_UNREADABLE)
    out = _result(rows, declared, reasons, retiered=False, stated=stated)
    out["unread"] = False
    return out


def _fuzz(seed, count):
    rng = random.Random(seed)
    steps = 0
    values = sorted(set(BLAST_RADIUS) | {"a-new-thing", ""})
    data_values = sorted(set(DATA) | {"a-new-thing", ""})
    undo_values = sorted(set(UNDO) | {"<=3", ""})
    paths = ["core/ledger.py", "core/tests/test_x.py", "docs/controls/x.json",
             "scratch/tmp.txt", "integration/shared/version.json",
             "/outside/x.py", "", "a/../b.py", ".github/workflows/ci.yml"]

    def declaration():
        payload = {"blast_radius": rng.choice(values),
                   "data": rng.choice(data_values),
                   "undo_hours": rng.choice(undo_values)}
        if rng.random() < 0.15:
            payload["surprise"] = True
        return payload

    def diff():
        payload = {"paths": [rng.choice(paths)
                             for _ in range(rng.randint(0, 4))],
                   "data": rng.choice(data_values),
                   "undo_hours": rng.choice(undo_values)}
        if rng.random() < 0.15:
            payload["paths"] = rng.choice([[], "not-a-list", [1, 2]])
        if rng.random() < 0.15:
            payload["surprise"] = True
        return payload

    def check_common(declared, out):
        assert out["tier"] in TIERS, out
        assert TIER_RANK[out["tier"]] >= TIER_RANK[declared], out
        if out["retiered"]:
            assert out["tier"] == "T3", out
        for name, tier in out["rows"].items():
            assert tier in TIERS, (name, tier)
        assert out["rows"]["blast_radius"] in TIERS, out

    lowering = path_classes({"extend": [{"tier": "T0", "pattern": ".*"}]})
    for rel in paths:
        base = _path_tier(rel)
        if base == "unknown":
            continue
        raised = _path_tier(rel, lowering)
        assert TIER_RANK[raised] >= TIER_RANK[base], (rel, base, raised)

    for _ in range(count):
        declared = rng.choice(TIERS)
        steps += 1
        payload = declaration()
        try:
            out = admission(declared, payload)
        except TierRefused as exc:
            assert exc.code == TIER_DECLARATION_REFUSED, exc.code
        else:
            check_common(declared, out)
            assert admission(declared, payload) == out, "admission is not repeatable"
        steps += 1
        payload = diff()
        try:
            out = merge(declared, payload)
        except TierRefused as exc:
            assert exc.code == TIER_DIFF_UNREADABLE, exc.code
        else:
            check_common(declared, out)
            assert out["tier"] == "T3" or not out["unread"], out
            assert merge(declared, payload) == out, "merge is not repeatable"
        steps += 1
        # a kill: the file is gone between two reads
        out = merge_path(declared, "no-such-dir/no-such-diff.json")
        assert out["tier"] == "T3" and out["unread"], out
        # a repeat: the same gone file answers the same
        assert merge_path(declared, "no-such-dir/no-such-diff.json") == out
    return {"ok": True, "seed": seed, "count": count, "steps": steps}


def _print(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tier.py")
    sub = parser.add_subparsers(dest="command", required=True)
    adm = sub.add_parser("admission")
    adm.add_argument("--declared", required=True)
    adm.add_argument("--declaration", required=True)
    mrg = sub.add_parser("merge")
    mrg.add_argument("--declared", required=True)
    mrg.add_argument("--diff", required=True)
    mrg.add_argument("--path-classes", default=None,
                     help="a project config that APPENDS path classes")
    fuzz = sub.add_parser("fuzz")
    fuzz.add_argument("--seed", type=int, required=True)
    fuzz.add_argument("--count", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "admission":
            _print(admission_path(args.declared, args.declaration))
        elif args.command == "merge":
            classes = (path_classes(_read(args.path_classes, name="path-classes"))
                       if args.path_classes else None)
            _print(merge_path(args.declared, args.diff, classes))
        else:
            answer = _fuzz(args.seed, args.count)
            _print(answer)
            return 0
    except TierRefused as exc:
        _print({"refused": exc.code, "code": exc.code, "detail": exc.detail})
        return 2
    except (ValueError, TypeError, KeyError, OSError) as exc:
        _print({"refused": TIER_ARGUMENT, "code": TIER_ARGUMENT,
                "detail": "%s: %s" % (type(exc).__name__, exc)})
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
