#!/usr/bin/env python3
"""at_receipts — the receipt that makes an acceptance item's `at_green` true.

`hold_eval.at_green` reads the governor's own record of a run. `gov/receipts.py`
(RECEIPT) writes one receipt per lane head for "the required runs at the head" —
that acceptance item is not an AT id, so no shipped code ever wrote a receipt an
acceptance item could be green on. This module is that producer.

What is observed
================
The **head of each target's base branch** — the landed tree, not a lane's
feature head — and its evidence through RECEIPT's own functions, unchanged:
`receipts._runs` (every run of that SHA, read back), `receipts._required` (the
required job names from the base's inventory) and `receipts._verdict` (the run
the evidence stands on), and the code host's `tree_of` for the tree id. Nothing
here re-implements a verdict.

Which acceptance items
======================
`docs/traceability/at-registry.json` (the plan calls it
`docs/controls/at-registry.json`; this repository's file is the traceability one)
read **at that same commit** through the host's `read_blob`, so the receipts are
for the registry that landed. An AT is eligible when

  * its row's status is `built` (a `pending`, aliased or dropped row is skipped,
    and counted by name);
  * the row carries at least one `parts[].test`, and that test's **file** lies in
    a suite directory that a **required job** of the inventory really runs (the
    job's own steps in its workflow file, at that commit: `unittest discover -s`
    and the `@(...)` suite list).

An AT with no test, or with a test outside the suites, gets nothing, and the
stage **names it**: silence would read as green.

One receipt per acceptance item and tree
========================================
`ReceiptStore.issue`, `origin='code_host_run'`. Passed when RECEIPT's verdict is
a pass; **failed** when the head was observed and its run is red or a required
job is not `success` — that row is what makes `at_green` false again after a
green head, without deleting anything: `hold_eval.at_green` asks for the newest
receipt of the AT, and the newest is now this tree's failed row. A head whose
answer could not be read (no run yet, unreadable, no tree) writes **nothing** and
is named: the fact was not observed, and a failed row would block the same
tree's later green pass.

The same tree never gets a second row of the same status. A failed row followed
by a green rerun on the same tree **is** written — a rerun that goes green is a
new observation of the same tree, and the store's unique index is on passed rows.

The receipt names the target's own tracker ticket (`ticket_key` is required by
the store) and `landed:<head>` as its assignment: a landed tree is nobody's one
lane's assignment, and a prefix that cannot be confused with one is the honest
value. The AT id is the `acceptance_item`.

Bounded per tick: at most `MAX_PER_TICK` writes; the rest are named as deferred
and the next tick picks them up, because an AT that already has its row for this
tree is skipped.

Stdlib only, Python 3.10.
"""
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import receipts as receipts_module  # noqa: E402

INTERFACE = "AtReceipts"
#: The AT registry, at the landed commit (the plan's `docs/controls/` is a slip
#: in the brief; this tree keeps it under `docs/traceability/`).
AT_REGISTRY = "docs/traceability/at-registry.json"
ORIGIN = "code_host_run"
ISSUER = "governor"
PROVIDER = "code_host_run"
#: At most this many receipts are written per tick; the rest wait for the next.
MAX_PER_TICK = 40
#: The verdict reasons that are an observation of red, not of "nothing read".
RED_CODES = ("run_not_success", "run_earlier_red", "job_not_success",
             "job_missing", "job_state_unknown")

REASONS = {
    "no_code_host": "no code host is built, so no run can be observed",
    "no_targets": "the configuration names no governed lane",
    "ticket_missing": "the target's ticket is not in the store",
    "head_unreadable": "the base branch's head could not be read",
    "tree_unread": "the host states no tree for the head",
    "run_unreadable": "a run of the head could not be read",
    "run_missing": "no run of the head exists",
    "run_ambiguous": "runs of the head carry no host order to pick between them",
    "run_other_head": "a run of this head's list names another commit",
    "inventory_missing": "the base states no required-job inventory",
    "inventory_unreadable": "the required-job inventory could not be read",
    "inventory_item": "the required-job inventory is malformed",
    "registry_unreadable": "the AT registry at the head could not be read",
    "suites_unreadable": "a required job's suites could not be read",
    "receipt_unprovable": "the observation passed and the receipt was refused",
}

#: `  suites:` — a job id at the workflow's job indentation.
_JOB = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*$")
_JOB_ANY = re.compile(r"^  \S")
_DISCOVER = re.compile(r"discover\s+-s\s+[\"']?([A-Za-z0-9_./-]+)")
_QUOTED = re.compile(r"\"([A-Za-z0-9_./-]+)\"")


def _reason(code, subject="", detail=""):
    if code not in REASONS:
        raise ValueError("%r is not an at_receipts reason; known: %s"
                         % (code, ", ".join(sorted(REASONS))))
    return {"call": "at_receipts", "code": code, "subject": str(subject)[:200],
            "detail": str(detail)[:600], "text": REASONS[code]}


def slug(at_id):
    """A receipt id segment for an AT id that may carry a space (`per-id table`)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(at_id or "")).strip("-")


def _arrays(body):
    """Every `@( ... )` group's text, balanced, so a quoted path outside it is not read."""
    out, index = [], 0
    while True:
        start = body.find("@(", index)
        if start < 0:
            return out
        depth, cursor = 0, start + 1
        while cursor < len(body):
            char = body[cursor]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    break
            cursor += 1
        out.append(body[start + 2:cursor])
        index = cursor + 1


def suite_dirs(text):
    """The suite directories one workflow states, or `None` when it cannot be read.

    Read the way the job writes it: `python -m unittest discover -s <dir>`, or a
    PowerShell array (the CI's own `$suites = @( "core/tests", ... )`) whose
    quoted members are relative paths. A block with neither is not a suite list.
    """
    try:
        body = text.decode("utf-8") if isinstance(text, (bytes, bytearray)) \
            else str(text)
    except UnicodeDecodeError:
        return None
    found = [one for one in _DISCOVER.findall(body)]
    for group in _arrays(body):
        for one in _QUOTED.findall(group):
            if "/" in one:
                found.append(one)
    if not found:
        return None
    return tuple(dict.fromkeys(one.strip("/") for one in found if one.strip("/")))


def job_block(text, job):
    """One job's own lines from a workflow file, or None when it is not there."""
    body = text.decode("utf-8") if isinstance(text, (bytes, bytearray)) else str(text)
    out, inside = [], False
    for line in body.splitlines():
        if not inside:
            hit = _JOB.match(line)
            if hit and hit.group(1) == job:
                inside = True
            continue
        if _JOB_ANY.match(line) or (line.strip() and not line.startswith(" ")):
            break
        out.append(line)
    return "\n".join(out) if inside else None


def suites_of(host, head, job_names):
    """Every suite directory a required job runs at `head`; `(dirs, why)`."""
    names = tuple(job_names or ())
    if not names:
        return None, _reason("inventory_missing", head,
                             "the inventory names no job")
    dirs, unread = [], []
    for job in names:
        try:
            paths = _job_bodies(host, head, job)
        except ifc.InterfaceRefused as exc:
            unread.append("%s: %s" % (job, exc.code))
            continue
        seen = False
        for text in paths:
            block = job_block(text, job)
            if block is None:
                continue
            found = suite_dirs(block)
            if found:
                dirs.extend(found)
                seen = True
        if not seen:
            unread.append(job)
    if not dirs:
        return None, _reason("suites_unreadable", ", ".join(names),
                             "no required job names a suite: %s"
                             % (", ".join(unread) or "none read"))
    return tuple(dict.fromkeys(dirs)), None


def _job_bodies(host, head, job):
    """Every workflow file the inventory maps to a job name, at the head."""
    import inventory
    text = host.read_blob(head, inventory.PREPUSH_PATH)
    try:
        body = json.loads(text.decode("utf-8") if isinstance(text, (bytes, bytearray))
                          else str(text))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ifc.InterfaceRefused("AtReceipts", "prepush",
                                   ifc.SCHEMA_REFUSED,
                                   "the pre-push file is not JSON: %s" % (exc,))
    files = (body.get("workflows") or {}).get(job) or []
    if not files:
        raise ifc.InterfaceRefused(
            "AtReceipts", "prepush", ifc.ADAPTER_UNKNOWN,
            "the pre-push file maps no workflow to %r" % (job,))
    return [host.read_blob(head, one) for one in files]


def registry(host, head):
    """The AT registry at the landed commit; `(entries, why)`."""
    try:
        raw = host.read_blob(head, AT_REGISTRY)
    except ifc.InterfaceRefused as exc:
        return None, _reason("registry_unreadable", AT_REGISTRY,
                             "%s: %s" % (exc.code, exc.detail or ""))
    try:
        body = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray))
                          else str(raw))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, _reason("registry_unreadable", AT_REGISTRY, str(exc))
    entries = body.get("entries") if isinstance(body, dict) else None
    if not isinstance(entries, dict):
        return None, _reason("registry_unreadable", AT_REGISTRY,
                             "no 'entries' object")
    return entries, None


def eligible(entries, dirs):
    """`(rows, skipped)`: the ATs this stage may receipt, and why the rest may not."""
    rows, skipped = [], {"not_built": [], "no_test": [], "outside_suites": []}
    for at_id in sorted(entries or ()):
        row = entries[at_id] if isinstance(entries[at_id], dict) else {}
        if str(row.get("status") or "") != "built":
            skipped["not_built"].append(at_id)
            continue
        tests = []
        for part in row.get("parts") or ():
            if not isinstance(part, dict):
                continue
            found = part.get("test")
            if isinstance(found, str):
                tests.append(found)
            elif isinstance(found, list):
                tests.extend(one for one in found if isinstance(one, str))
        if not tests:
            skipped["no_test"].append(at_id)
            continue
        files = [one.split("::", 1)[0].strip() for one in tests]
        inside = [one for one in files
                  if any(one == suite or one.startswith(suite + "/")
                         for suite in dirs)]
        if not inside:
            skipped["outside_suites"].append(at_id)
            continue
        rows.append({"at": at_id, "test": sorted(set(inside))[0],
                     "tests": sorted(set(inside))})
    return rows, skipped


def _rows(conn, at_id, tree, status):
    return conn.execute(
        "SELECT id FROM receipts WHERE acceptance_item=? AND tree_hash=? AND "
        "terminal_status=? ORDER BY rowid DESC", (at_id, tree, status)).fetchall()


def write_one(store, conn, *, at_id, ticket, tree, head, status, run_id,
              artifact, required, at=None):
    """One receipt for one AT and tree; `(state, id, why)`."""
    if status == "passed" and _rows(conn, at_id, tree, "passed"):
        return "covered", _rows(conn, at_id, tree, "passed")[0]["id"], None
    if status != "passed":
        if _rows(conn, at_id, tree, "passed"):
            return "covered", _rows(conn, at_id, tree, "passed")[0]["id"], None
        if _rows(conn, at_id, tree, status):
            return "covered", _rows(conn, at_id, tree, status)[0]["id"], None
    receipt_id = "R-AT-%s-%s-%s" % (slug(at_id), tree[:12], status[:4])
    one = ifc.Receipt(
        receipt_id=receipt_id, ticket_key=ticket, acceptance_item=at_id,
        assignment_id="landed:%s" % head[:12], provider_kind=PROVIDER,
        provider_id=run_id, origin=ORIGIN, input_hash=head,
        artifact_hash=artifact, tree_hash=tree, observed_tree_hash=tree,
        terminal_status=status, verified_tree=tree, issued_by=ISSUER,
        issued_at=clock.now(at), usage_state="unknown", usage_id=None)
    try:
        stored = store.issue(one)
    except ifc.InterfaceRefused as exc:
        return "refused", None, _reason("receipt_unprovable", receipt_id,
                                        "%s: %s" % (exc.code, exc.detail or ""))
    return "issued", stored.receipt_id, None


def stage(governor, report=None, at=None):
    """One tick's AT receipts for the landed trees of every target."""
    host = getattr(governor, "code_host", None)
    if host is None:
        return {"state": "absent", "code": "no_code_host", "trees": [],
                "issued": [], "covered": [], "named": [], "deferred": [],
                "eligible": 0, "skipped": {}}
    import targets as targets_module
    seen, targets = set(), []
    for document in governor.targets or ():
        try:
            one = targets_module.read(document)
        except Exception:                          # noqa: BLE001 - named below
            continue
        key = (str(one.repo), str(one.base_ref))
        if key in seen:
            continue
        seen.add(key)
        targets.append(one)
    if not targets:
        return {"state": "absent", "code": "no_targets", "trees": [],
                "issued": [], "covered": [], "named": [], "deferred": [],
                "eligible": 0, "skipped": {}}
    import receipt_store
    store = receipt_store.ReceiptStore(governor.store())
    conn = governor.store().connection()
    body = {"state": "read", "code": None, "trees": [], "issued": [],
            "covered": [], "named": [], "deferred": [], "eligible": 0,
            "skipped": {}}
    budget = MAX_PER_TICK
    for target in targets:
        entry = {"target": str(target.key), "lane": str(target.lane),
                 "base_ref": str(target.base_ref), "repo": str(target.repo),
                 "head": None, "tree": None, "green": None, "eligible": 0,
                 "issued": [], "covered": [], "named": [], "deferred": []}
        body["trees"].append(entry)
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (target.tracker_ticket,)).fetchone() is None:
            why = _reason("ticket_missing", target.tracker_ticket)
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        head, why = _head(host, str(target.base_ref))
        if why is not None:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        entry["head"] = head
        try:
            tree = host.tree_of(head)
        except ifc.InterfaceRefused as exc:
            why = _reason("tree_unread", head, "%s: %s"
                          % (exc.code, exc.detail or ""))
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        entry["tree"] = str(tree)
        read_runs, why = receipts_module._runs(host, str(target.repo), head)
        if why is not None:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        required, why = receipts_module._required(host, str(target.base_ref))
        if why is not None:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        chosen, why = receipts_module._verdict(read_runs, head, required)
        if why is not None:
            if why["code"] not in RED_CODES:
                entry.update(state="not_observed", code=why["code"],
                             detail=why["detail"])
                body["named"].append(why)
                continue
            chosen = None
        status = "passed" if chosen is not None else "failed"
        entry["green"] = status == "passed"
        rows, skipped = _registered(host, head, required)
        body["skipped"] = _merge_skipped(body.get("skipped") or {}, skipped)
        entry["eligible"] = len(rows)
        body["eligible"] += len(rows)
        artifact = receipts_module._evidence_hash(
            read_runs, head, str(tree), required)
        run_id = str(getattr(chosen, "run_id", "") or "") if chosen is not None \
            else str((why or {}).get("subject", ""))
        for row in rows:
            if budget <= 0:
                entry["deferred"].append(row["at"])
                body["deferred"].append(row["at"])
                continue
            state, receipt_id, refused = write_one(
                store, conn, at_id=row["at"], ticket=target.tracker_ticket,
                tree=str(tree), head=head, status=status, run_id=run_id,
                artifact=artifact, required=required, at=at)
            if state in ("issued", "covered"):
                budget -= 1 if state == "issued" else 0
                entry[state].append(receipt_id)
                body[state].append(receipt_id)
                continue
            entry["named"].append(refused["code"])
            body["named"].append(refused)
        entry["state"] = "observed"
    body["state"] = "read"
    return body


def _head(host, ref):
    try:
        head = host.read_head(ref)
    except ifc.InterfaceRefused as exc:
        return None, _reason("head_unreadable", ref, "%s: %s"
                             % (exc.code, exc.detail or ""))
    if not isinstance(head, str) or not head.strip():
        return None, _reason("head_unreadable", ref, "the host states no head")
    return head.strip(), None


def _registered(host, head, required):
    """`(rows, skipped)` from the registry and suites at the head.

    A registry, suite list or inventory this stage cannot read is not a pass: the
    rows are empty and the reason is named, so the report says why an AT got
    nothing.
    """
    entries, why = registry(host, head)
    if why is not None:
        return [], {"registry": [why]}
    dirs, why = suites_of(host, head, required)
    if why is not None:
        return [], {"suites": [why]}
    return eligible(entries, dirs)


def _merge_skipped(left, right):
    out = {key: list(value) for key, value in (left or {}).items()}
    for key, value in (right or {}).items():
        out.setdefault(key, []).extend(value)
    return out
