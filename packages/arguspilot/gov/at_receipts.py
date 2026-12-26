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
required job names from the base's inventory), `receipts._verdict` (the run the
evidence stands on) and `receipts.tree_of` with the governor's own checkout, so a
host that states no tree id (Bitbucket's REST surface) is proved from git. Nothing
here re-implements a verdict or a tree read.

The landed tree is **recorded** (`landed()`, one ledger event per change of the
head, tree, runs' answer or completeness, per repo and base). That record is what
`at_green` asks about: not "the newest receipt of the AT", which a revert would
poison (green tree, red tree, back to the green tree: the newest row is still the
red one), but "does the tree that is landed NOW have a passed receipt".

Which acceptance items
======================
`docs/traceability/at-registry.json` (the plan calls it
`docs/controls/at-registry.json`; this repository's file is the traceability one)
read **at that same commit** through the host's `read_blob`, so the receipts are
for the registry that landed. An AT is eligible only when

  * its row's status is `built`;
  * **every** part carries a test — a part with no test is an unproven part, and
    the AT gets nothing and is named (`partial`, with the part indices);
  * **every** part's test file lies in a suite directory that a required job of
    the inventory really runs (the job's own steps in its workflow file at that
    commit: `unittest discover -s`, or the `@( ... )` suite array).

One receipt per acceptance item and tree
========================================
`ReceiptStore.issue`, `origin='code_host_run'`. Passed when RECEIPT's verdict is
a pass; failed when the head was observed and its run is red or a required job is
not `success` — so the tree that just landed red has no passed receipt, and
`at_green` is false for it without a row being deleted. A head whose answer could
not be read (no run, unreadable, no tree) writes nothing and is named; the record
says `complete: false`, so nothing was settled.

The same tree never gets a second row of the same status. A failed row followed
by a green rerun on the same tree **is** written: a rerun that goes green is a new
observation of the same tree, and the store's unique index is on passed rows.

The receipt names the target's own tracker ticket (`ticket_key` is required by the
store) and `landed:<head>` as its assignment: a landed tree is nobody's one lane's
assignment, and a prefix that cannot be confused with one is the honest value.

The cost
========
A full stage reads the head, the tree, the runs, the inventory, the registry and
the workflow. When the head and the runs' answer are **unchanged** since the last
complete stage for that repo and base, only those two are read and nothing is
written: a tree, a registry, a suite list and an inventory are functions of the
head, so nothing else can have changed. At most `MAX_PER_TICK` writes a tick; the
rest are deferred, and a stage that deferred or refused anything records
`complete: false` so the next tick re-reads in full.

Stdlib only, Python 3.10.
"""
import hashlib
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
#: The landed-tree record: one note per base, whose newest row is the state.
BASE_ENTITY = "base"
BASE_KIND = "note"

REASONS = {
    "no_code_host": "no code host is built, so no run can be observed",
    "no_targets": "the configuration names no governed lane",
    "ticket_missing": "the target's ticket is not in the store",
    "head_unreadable": "the base branch's head could not be read",
    "tree_unread": "no tree could be proved for the head",
    "run_unreadable": "a run of the head could not be read",
    "inventory_missing": "the base states no required-job inventory",
    "inventory_unreadable": "the required-job inventory could not be read",
    "inventory_item": "the required-job inventory is malformed",
    "registry_unreadable": "the AT registry at the head could not be read",
    "suites_unreadable": "a required job's suites could not be read",
    "receipt_unprovable": "the observation passed and the receipt was refused",
    "hold_outside_any_target": "no target's lane or ticket covers the hold",
    "hold_ambiguous": "more than one target covers the hold's scope",
    "landed_unknown": "no landed tree is recorded for the base",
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
    """Every `@( ... )` group's text, balanced, so a path outside it is not read."""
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


def _tests(part):
    found = part.get("test") if isinstance(part, dict) else None
    if isinstance(found, str):
        return [found]
    if isinstance(found, list):
        return [one for one in found if isinstance(one, str) and one.strip()]
    return []


def _inside(path, dirs):
    return any(path == suite or path.startswith(suite + "/") for suite in dirs)


def eligible(entries, dirs):
    """`(rows, skipped)`: the ATs this stage may receipt, and why the rest may not.

    Every part must carry a test and every test must lie in a suite: one part
    without a test, or one outside the suites, leaves the AT unproven — the parts
    of a row are one claim, and half of it is not the claim.
    """
    rows = []
    skipped = {"not_built": [], "no_test": [], "partial": {},
               "outside_suites": []}
    for at_id in sorted(entries or ()):
        row = entries[at_id] if isinstance(entries[at_id], dict) else {}
        if str(row.get("status") or "") != "built":
            skipped["not_built"].append(at_id)
            continue
        parts = [one for one in (row.get("parts") or ()) if isinstance(one, dict)]
        if not parts:
            skipped["no_test"].append(at_id)
            continue
        files, unproven = [], []
        for index, part in enumerate(parts):
            found = _tests(part)
            if not found:
                unproven.append(index)
                continue
            for one in found:
                files.append(one.split("::", 1)[0].strip())
        if unproven:
            skipped["partial"][at_id] = unproven
            continue
        outside = [one for one in files if not _inside(one, dirs)]
        if outside:
            skipped["outside_suites"].append(at_id)
            continue
        rows.append({"at": at_id, "test": sorted(set(files))[0],
                     "tests": sorted(set(files))})
    return rows, skipped


def runs_digest(head, read_runs):
    """The runs' answer for one head: ids, SHAs, states and jobs, hashed."""
    body = {"head": head,
            "runs": [{"id": str(getattr(one, "run_id", "")),
                      "sha": str(getattr(one, "sha", "") or ""),
                      "status": str(getattr(one, "status", "") or ""),
                      "started_at": getattr(one, "started_at", None),
                      "jobs": list(getattr(one, "jobs", ()) or ())}
                     for one in sorted(read_runs,
                                       key=lambda one: str(
                                           getattr(one, "run_id", "")))]}
    return hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")).hexdigest()


def _entity(repo, base_ref):
    return "%s@%s" % (str(repo), str(base_ref))


def landed(conn, repo, base_ref):
    """The newest landed-tree record for (repo, base); `None` when none is."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (BASE_ENTITY, _entity(repo, base_ref))
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] if hasattr(row, "keys") else row[0])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def record_landed(ledger, conn, repo, base_ref, *, head, tree, digest, verdict,
                  complete, run="", at=None, error=""):
    """One event when the base's observation changed; the newest row is the state.

    An **incomplete** observation (a read that failed, a write deferred) never
    replaces the last complete tree with an empty one: it carries on that tree
    and the time of the **last complete** read (`last_read`) beside the error, so
    a hold can say "landed tree not readable now, last read <when>" and stay held
    instead of reading the empty record as "no landed tree is recorded". The
    carry lasts across failures, not for one: the previous record may itself be a
    failed read, and it still holds the tree and the time (`last_read`) of the
    last complete one. A failure that changes nothing but the clock writes no new
    event. A caller that has a *complete* observation always writes the tree it
    read.
    """
    entity = _entity(repo, base_ref)
    last = landed(conn, repo, base_ref)
    kept = None
    if not complete and isinstance(last, dict) and last.get("tree"):
        kept = last
    last_read = ""
    if kept is not None:
        last_read = str(kept.get("at") or "") if kept.get("complete") \
            else str(kept.get("last_read") or "")
    now = {"head": str(head), "tree": str(tree or (kept or {}).get("tree") or ""),
           "runs": str(digest), "verdict": str(verdict or ""),
           "complete": bool(complete),
           "run": str(run or ""), "at": clock.now(at),
           "error": str(error or ""),
           "last_read": last_read}
    if last is not None and all(last.get(key) == now[key]
                                for key in ("head", "tree", "runs", "verdict",
                                            "complete", "run", "error",
                                            "last_read")):
        return None
    revision = ledger.current_revision(conn, BASE_ENTITY, entity)
    event = ifc.Event(event_id="%s:%d" % (entity, revision + 1),
                      kind=BASE_KIND, entity_type=BASE_ENTITY, entity_id=entity,
                      at=now["at"], actor="governor", actor_role="governor",
                      payload=now)
    with ledger.unit(conn):
        ledger.append(conn, event, revision)
    return now


def at_green(conn, at_id, tree):
    """Does the tree that is landed now have a passed receipt for this AT?"""
    if not isinstance(tree, str) or not tree:
        return False
    row = conn.execute(
        "SELECT 1 FROM receipts WHERE acceptance_item=? AND tree_hash=? AND "
        "terminal_status='passed' LIMIT 1", (str(at_id), tree)).fetchone()
    return row is not None


def target_for(governor, scope):
    """`(targets, why)`: the one target whose lane or ticket covers the scope."""
    import state_commands
    import targets as targets_module
    covers = state_commands.StateCommands._scope_covers
    found = []
    for document in governor.targets or ():
        try:
            one = targets_module.read(document)
        except Exception:                          # noqa: BLE001 - named later
            continue
        if covers(scope, one.lane, one.tracker_ticket, "dispatch"):
            found.append(one)
    if len(found) == 1:
        return found[0], None
    if not found:
        return None, _reason("hold_outside_any_target", str(scope),
                             "no target's lane or ticket covers the hold")
    return None, _reason("hold_ambiguous", str(scope),
                         "targets %s cover it" % ([one.key for one in found],))


def _rows(conn, at_id, tree, status):
    return conn.execute(
        "SELECT id FROM receipts WHERE acceptance_item=? AND tree_hash=? AND "
        "terminal_status=? ORDER BY rowid DESC", (at_id, tree, status)).fetchall()


def write_one(store, conn, *, at_id, ticket, tree, head, status, run_id,
              artifact, at=None):
    """One receipt for one AT and tree; `(state, id, why)`."""
    passed = _rows(conn, at_id, tree, "passed")
    if passed:
        return "covered", passed[0]["id"], None
    if status != "passed" and _rows(conn, at_id, tree, status):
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
                "unchanged": [], "eligible": 0, "skipped": {}}
    import targets as targets_module
    seen, targets = set(), []
    for document in governor.targets or ():
        try:
            one = targets_module.read(document)
        except Exception:                          # noqa: BLE001 - no target
            continue
        key = (str(one.repo), str(one.base_ref))
        if key in seen:
            continue
        seen.add(key)
        targets.append(one)
    if not targets:
        return {"state": "absent", "code": "no_targets", "trees": [],
                "issued": [], "covered": [], "named": [], "deferred": [],
                "unchanged": [], "eligible": 0, "skipped": {}}
    import receipt_store
    ledger = governor.store()
    store = receipt_store.ReceiptStore(ledger)
    conn = ledger.connection()
    body = {"state": "read", "code": None, "trees": [], "issued": [],
            "covered": [], "named": [], "deferred": [], "unchanged": [],
            "eligible": 0, "skipped": {}}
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
            # a read that failed is recorded: the last complete tree is kept,
            # the record says it is not this tick's answer, so a hold cannot
            # read a stale tree as today's
            last = landed(conn, str(target.repo), str(target.base_ref)) or {}
            record_landed(ledger, conn, target.repo, target.base_ref,
                          head=str(last.get("head") or ""),
                          tree="", digest=str(last.get("runs") or ""),
                          verdict="", complete=False, at=at,
                          error=str(why["code"] or ""))
            continue
        entry["head"] = head
        read_runs, why = receipts_module._runs(host, str(target.repo), head)
        if why is not None:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        digest = runs_digest(head, read_runs)
        last = landed(conn, str(target.repo), str(target.base_ref))
        if last is not None and last.get("head") == head \
                and last.get("runs") == digest and last.get("complete"):
            # the head and the runs' answer are what it was: nothing else the
            # stage reads can have changed, so only those two were read
            entry.update(state="unchanged", tree=last.get("tree"))
            body["unchanged"].append(str(target.key))
            continue
        required, why = receipts_module._required(host, str(target.base_ref))
        if why is not None:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            record_landed(ledger, conn, target.repo, target.base_ref, head=head,
                          tree="", digest=digest, verdict="", complete=False,
                          at=at, error=str(why.get("code") or ""))
            continue
        chosen, why = receipts_module._verdict(read_runs, head, required)
        status = "passed" if chosen is not None else "failed"
        if why is not None and why["code"] not in RED_CODES:
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            record_landed(ledger, conn, target.repo, target.base_ref, head=head,
                          tree="", digest=digest, verdict="", complete=False,
                          at=at, error=str(why.get("code") or ""))
            continue
        answer = receipts_module.tree_of(host, head,
                                         checkout=receipts_module.checkout_of(
                                             governor))
        if not answer.tree:
            why = _reason("tree_unread", head, answer.why or "no tree")
            entry.update(state="not_observed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            record_landed(ledger, conn, target.repo, target.base_ref, head=head,
                          tree="", digest=digest, verdict="", complete=False,
                          at=at, error=str(why.get("code") or ""))
            continue
        tree = answer.tree
        entry["tree"] = tree
        entry["green"] = status == "passed"
        rows, skipped = _registered(host, head, required)
        body["skipped"] = _merge_skipped(body.get("skipped") or {}, skipped)
        entry["eligible"] = len(rows)
        body["eligible"] += len(rows)
        artifact = receipts_module._evidence_hash(read_runs, head, tree, required)
        run_id = str(getattr(chosen, "run_id", "") or "") if chosen is not None \
            else str((why or {}).get("subject", ""))
        complete = True
        for row in rows:
            if budget <= 0:
                entry["deferred"].append(row["at"])
                body["deferred"].append(row["at"])
                complete = False
                continue
            state, receipt_id, refused = write_one(
                store, conn, at_id=row["at"], ticket=target.tracker_ticket,
                tree=tree, head=head, status=status, run_id=run_id,
                artifact=artifact, at=at)
            if state == "issued":
                budget -= 1
            if state in ("issued", "covered"):
                entry[state].append(receipt_id)
                body[state].append(receipt_id)
                continue
            entry["named"].append(refused["code"])
            body["named"].append(refused)
            complete = False
        entry["state"] = "observed"
        record_landed(ledger, conn, target.repo, target.base_ref, head=head,
                      tree=tree, digest=digest, verdict=status, complete=complete,
                      run=run_id, at=at)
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
    out = {}
    for source in (left or {}, right or {}):
        for key, value in source.items():
            if isinstance(value, dict):
                out.setdefault(key, {}).update(value)
            else:
                out.setdefault(key, []).extend(value)
    return out
