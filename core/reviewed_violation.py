#!/usr/bin/env python3
"""reviewed_violation — where a reviewer's violation is recorded, and its check.

CTL-1 R11 (plan 5 #14): for the controls on **merge, Done, publish and custody**
"the step's other-family reviewer adds one violation the author has not seen".
Until this module, that sentence had no place to live in: a control's seed is the
author's own, so a control could read live while refusing nothing a reviewer would
try.

**The place.** One file per control, `docs/controls/reviewed/<control id>.json`:

    {"schema": "bvh.controls.reviewed/1",
     "control": "ctl-mrg-1-required-jobs",
     "reviewer": "<who wrote the violation, not the control's author>",
     "violation": "<what the reviewer wrote, in their words>",
     "refused": true,
     "code": "<the code the control answered>",
     "seed_sha256": "<the canonical seed the record was made against>",
     "ran": "<the command and the run it ran in>",
     "at": "<zoned UTC>"}

**The check.** Every live control whose requirement is one of the four families
must be either recorded here or named in `docs/controls/reviewed/pending.json`
with the step that still owes it — the same shape as `docs/controls/pending.json`:
a control that is neither is a refusal, and a pending row that outlives its
reason is a refusal too. A record is *not* taken on faith: it must be refused,
name a reviewer and a code, and carry the seed's canonical hash, so a seed edited
after the review voids it (`reviewed_seed_changed`). Nothing here reads the
calibration record (`core/gate_calibration.py`); that is CTL-6's and S11f-B's.

The content of a record comes from a reviewer. This module cannot write it and
does not invent it.

Stdlib only, Python 3.10.

CLI:
  python core/reviewed_violation.py --check [--json]
Exit 0 = every covered control is recorded or pending, and every record holds;
1 = a refusal, printed with its code.
"""
import argparse
import glob
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

SCHEMA = "bvh.controls.reviewed/1"
PENDING_SCHEMA = "bvh.controls.reviewed-pending/1"
REGISTRY_DIR = os.path.join("docs", "controls", "registry")
REVIEWED_DIR = os.path.join("docs", "controls", "reviewed")
PENDING_NAME = "pending.json"

#: The plan's four families (R11), by the requirement id's prefix. A control
#: whose requirement starts with one of these is one a reviewer must try to break.
FAMILIES = (
    ("merge", ("MRG-1", "MRG-2", "MRG-4", "MRG-5")),
    ("done", ("CLO-1", "CLO-3", "CLO-4")),
    ("publish", ("PUB-1a",)),
    ("custody", ("STO-3", "STO-4")),
)

#: Every code this check answers, so a reader can count them.
CODES = ("registry_unreadable", "reviewed_missing", "reviewed_shape",
         "reviewed_unknown_control", "reviewed_family_mismatch",
         "reviewed_reviewer_missing", "reviewed_not_refused",
         "reviewed_code_missing", "reviewed_seed_changed",
         "pending_shape", "pending_unknown_control", "pending_stale",
         "pending_family_mismatch")

TEXT_FIELDS = ("reviewer", "violation", "code", "ran", "at", "seed_sha256")

#: The control this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-1-reviewed-violation",)


class ReviewedRefused(RuntimeError):
    """The reviewed-violation record cannot be trusted."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__("%s: %s" % (code, self.detail) if self.detail else code)


def _problem(code, subject, detail=""):
    return {"code": code, "subject": str(subject), "detail": str(detail)[:600]}


def family_of(requirement):
    """`merge`, `done`, `publish` or `custody`, or None for a control outside them."""
    for name, ids in FAMILIES:
        if requirement in ids:
            return name
    return None


def seed_hash(seed):
    """The canonical hash of one control's seed, as the registry states it."""
    return hashlib.sha256(
        json.dumps(seed, sort_keys=True).encode("utf-8")).hexdigest()


def read_registry(folder):
    """Every control of `folder`, with its own file named; strict about shape."""
    controls, problems = [], []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        name = os.path.basename(path)
        try:
            with open(path, encoding="utf-8") as handle:
                body = json.load(handle)
        except (OSError, ValueError) as exc:
            problems.append(_problem("registry_unreadable", name,
                                     "%s: %s" % (type(exc).__name__, exc)))
            continue
        rows = body.get("controls") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            problems.append(_problem("registry_unreadable", name,
                                     "no 'controls' list"))
            continue
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) \
                    or not row["id"].strip():
                problems.append(_problem("registry_unreadable",
                                         "%s controls[%d]" % (name, index),
                                         "a control names no id"))
                continue
            controls.append({"id": row["id"].strip(),
                             "requirement": str(row.get("requirement") or ""),
                             "state": str(row.get("state") or ""),
                             "module": str(row.get("module") or ""),
                             "seed": row.get("seed"),
                             "file": name})
    return controls, problems


def read_records(folder):
    """The records a reviewer wrote: one file per control, validated here."""
    records, problems = {}, []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        name = os.path.basename(path)
        if name == PENDING_NAME:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                body = json.load(handle)
        except (OSError, ValueError) as exc:
            problems.append(_problem("reviewed_shape", name,
                                     "%s: %s" % (type(exc).__name__, exc)))
            continue
        if not isinstance(body, dict) or body.get("schema") != SCHEMA:
            problems.append(_problem("reviewed_shape", name,
                                     "schema is %r, not %r"
                                     % (body.get("schema")
                                        if isinstance(body, dict) else type(
                                            body).__name__, SCHEMA)))
            continue
        control = body.get("control")
        if not isinstance(control, str) or not control.strip():
            problems.append(_problem("reviewed_shape", name, "no control id"))
            continue
        control = control.strip()
        missing = [field for field in TEXT_FIELDS
                   if not isinstance(body.get(field), str) or not body[field].strip()]
        if missing:
            problems.append(_problem("reviewed_shape", name,
                                     "empty field(s) %s" % (missing,)))
            continue
        if control in records:
            problems.append(_problem("reviewed_shape", name,
                                     "a second record for %r" % (control,)))
            continue
        body = dict(body, control=control, file=name)
        records[control] = body
    return records, problems


def read_pending(folder):
    """The rows that say which covered control still owes its review."""
    path = os.path.join(folder, PENDING_NAME)
    if not os.path.exists(path):
        return [], []
    try:
        with open(path, encoding="utf-8") as handle:
            body = json.load(handle)
    except (OSError, ValueError) as exc:
        return [], [_problem("pending_shape", PENDING_NAME,
                             "%s: %s" % (type(exc).__name__, exc))]
    if not isinstance(body, dict) or body.get("schema") != PENDING_SCHEMA:
        return [], [_problem("pending_shape", PENDING_NAME,
                             "schema is not %r" % (PENDING_SCHEMA,))]
    rows = body.get("rows")
    if not isinstance(rows, list):
        return [], [_problem("pending_shape", PENDING_NAME, "no 'rows' list")]
    out, problems = [], []
    for index, row in enumerate(rows):
        where = "%s rows[%d]" % (PENDING_NAME, index)
        if not isinstance(row, dict):
            problems.append(_problem("pending_shape", where, "not an object"))
            continue
        family = row.get("family")
        controls = row.get("controls")
        step = row.get("owner_step")
        reason = row.get("reason")
        if family not in [name for name, _ in FAMILIES]:
            problems.append(_problem("pending_shape", where,
                                     "family is %r" % (family,)))
            continue
        if controls is not None and (
                not isinstance(controls, list) or not controls
                or any(not isinstance(one, str) or not one.strip()
                       for one in controls)):
            problems.append(_problem("pending_shape", where,
                                     "controls is neither absent (the whole "
                                     "family) nor a list of ids"))
            continue
        if not isinstance(step, str) or not step.strip():
            problems.append(_problem("pending_shape", where, "no owner_step"))
            continue
        if not isinstance(reason, str) or len(reason.strip()) < 20:
            problems.append(_problem("pending_shape", where,
                                     "a reason shorter than 20 characters"))
            continue
        out.append({"family": family,
                    "controls": ([one.strip() for one in controls]
                                 if controls is not None else None),
                    "owner_step": step.strip(), "reason": reason.strip(),
                    "where": where})
    return out, problems


def check(registry_dir=REGISTRY_DIR, reviewed_dir=REVIEWED_DIR):
    """The whole answer: what is recorded, what is pending, and what is neither."""
    controls, problems = read_registry(registry_dir)
    records, record_problems = read_records(reviewed_dir)
    pending, pending_problems = read_pending(reviewed_dir)
    problems.extend(record_problems)
    problems.extend(pending_problems)
    by_id = {one["id"]: one for one in controls}
    covered = {one["id"]: (family_of(one["requirement"]), one)
               for one in controls if one["state"] == "live"
               and family_of(one["requirement"]) is not None}

    for control_id, record in sorted(records.items()):
        if control_id not in by_id:
            problems.append(_problem("reviewed_unknown_control", record["file"],
                                     "no control %r in the registry" % (control_id,)))
            continue
        requirement = by_id[control_id]["requirement"]
        if family_of(requirement) is None:
            problems.append(_problem("reviewed_family_mismatch", record["file"],
                                     "%r is %s, not one of the four families"
                                     % (control_id, requirement or "unstated")))
            continue
        if not record["violation"].strip():
            problems.append(_problem("reviewed_reviewer_missing", record["file"],
                                     "the violation carries no text"))
        if record.get("refused") is not True:
            problems.append(_problem("reviewed_not_refused", record["file"],
                                     "the reviewer's violation was not refused"))
        if not record["code"].strip():
            problems.append(_problem("reviewed_code_missing", record["file"],
                                     "the control answered no code"))
        seed = by_id[control_id].get("seed")
        if seed is None:
            problems.append(_problem("reviewed_seed_changed", record["file"],
                                     "the control states no seed to hold the "
                                     "record against"))
        elif record["seed_sha256"].strip() != seed_hash(seed):
            problems.append(_problem("reviewed_seed_changed", record["file"],
                                     "the seed changed after the review"))

    named = {}
    for row in pending:
        covered_here = ([control_id for control_id in row["controls"]]
                        if row["controls"] is not None
                        else [control_id for control_id in sorted(covered)
                              if covered[control_id][0] == row["family"]])
        for control_id in covered_here:
            if control_id in named:
                problems.append(_problem("pending_shape", row["where"],
                                         "%r is named twice" % (control_id,)))
                continue
            named[control_id] = row
            control = by_id.get(control_id)
            if control is None:
                problems.append(_problem("pending_unknown_control", row["where"],
                                         "no control %r in the registry"
                                         % (control_id,)))
                continue
            family = family_of(control["requirement"])
            if family is None:
                problems.append(_problem("pending_family_mismatch", row["where"],
                                         "%r is %s, not one of the four families"
                                         % (control_id, control["requirement"])))
                continue
            if family != row["family"]:
                problems.append(_problem("pending_family_mismatch", row["where"],
                                         "%r is in %s, not %s"
                                         % (control_id, family, row["family"])))
            if control_id in records:
                problems.append(_problem("pending_stale", row["where"],
                                         "%r has a record now; the row must go"
                                         % (control_id,)))
            if control["state"] != "live":
                problems.append(_problem("pending_stale", row["where"],
                                         "%r is %s, not live"
                                         % (control_id, control["state"] or "unstated")))

    missing = [control_id for control_id in sorted(covered)
               if control_id not in records and control_id not in named]
    for control_id in missing:
        problems.append(_problem("reviewed_missing", control_id,
                                 "%s control: no reviewer's violation recorded"
                                 % (covered[control_id][0],)))

    body = {"schema": "bvh.controls.reviewed-check/1",
            "ok": not problems,
            "code": problems[0]["code"] if problems else None,
            "registry": registry_dir,
            "reviewed": reviewed_dir,
            "covered": sorted(covered),
            "recorded": sorted(records),
            "pending": sorted(named),
            "missing": missing,
            "problems": problems,
            "counts": {"covered": len(covered), "recorded": len(records),
                       "pending": len(named), "missing": len(missing),
                       "refusals": len(problems)}}
    return body


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check the reviewers' violations for the merge, Done, "
                    "publish and custody controls (CTL-1 R11).")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--registry", default=REGISTRY_DIR)
    parser.add_argument("--reviewed", default=REVIEWED_DIR)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    body = check(args.registry, args.reviewed)
    if args.json:
        print(json.dumps(body, indent=2, sort_keys=True))
    elif body["ok"]:
        print("reviewed ok: %d covered, %d recorded, %d pending"
              % (body["counts"]["covered"], body["counts"]["recorded"],
                 body["counts"]["pending"]))
    else:
        print("reviewed REFUSED (%s):" % body["code"])
        for problem in body["problems"]:
            print("  %s %s: %s" % (problem["code"], problem["subject"],
                                   problem["detail"]))
    return 0 if body["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
