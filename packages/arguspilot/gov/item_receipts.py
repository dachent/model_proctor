#!/usr/bin/env python3
"""item_receipts — one passed receipt per acceptance item of a landed ticket.

`closure_record._bind` binds, for every acceptance item of a ticket and for the
owner's verbatim rule, one **passed** receipt with `ticket_key` = that ticket,
`acceptance_item` = the item's own text and `tree_hash` = the landed tree. Nothing
shipped wrote one, so no ticket could ever close (CLO-1). This module is that
producer, beside `at_receipts.py` and built on the same observation.

The ticket's own proof
======================
The acceptance text stays untouched — its hash and the owner's words do not move
— and the ticket's body carries one more section:

    ## Proof
    1: core/tests/test_gate.py::GateTest.test_a_refusal
    1: STO-4
    2: packages/arguspilot/tests/test_bar.py::Bar.test_the_head
    RULE: core/tests/test_rule.py::RuleTest

`<item number or RULE>: <test node id | AT id>`, one or more lines per item. An
item number is the ticket's own bullet order under its acceptance heading; `RULE`
is the owner's verbatim rule. Nothing is ever matched by similar words: an item
with no line gets no receipt and is named (`proof_missing`), and so is a line for
a number the ticket does not have (`proof_unknown_item`).

When an item is proven
======================
Two things, and both are read:

  * **the landed run is green** — the record `at_receipts.py` keeps for the
    ticket's base (`at_receipts.landed()`): its tree and its verdict, unchanged by
    this module. A red or unobserved head writes nothing and is named;
  * **every node it names is at that commit** — a test node's file must lie in a
    suite a required job runs and its class and method must be read out of the
    blob (AST, not the path); an AT id must be in `at-registry.json` at that
    commit and eligible (every part proven, the same rule `at_receipts.eligible`
    applies). A test that is not there is `test_missing`, outside the suites is
    `test_outside`, an unknown AT is `at_unknown`, a half-proven one is
    `at_partial`.

The ticket is analysed only when the host says its branch landed: `tickets.branch`
and `tickets.pr_number` are the ticket's own record, the PR is read back from the
host (`pr_state`), its state is `merged` and its head is that branch. When the
ticket's PR number is not recorded, the base containing the branch head
(`compare`) is the host's own answer that it landed.

The receipt
===========
`ReceiptStore.issue`, `origin='code_host_run'`, `acceptance_item` = the item's
text (canonicalised by `closure_record`'s own function, so the same text binds),
`tree_hash` = the landed tree, `provider_id` = the run the record stood on, and
`artifact_hash` = `proof_hash()` of the item's Proof nodes — so a Proof edited
after the receipt no longer matches it. The store allows one passed row per
(ticket, item, tree): an edited Proof is named `proof_changed` and no second row
is written; a changed Proof needs a new landing.

Bounded per tick (`MAX_PER_TICK` writes); an item already carrying its row for
this tree is skipped, so the next tick picks up the rest.

Stdlib only, Python 3.10.
"""
import ast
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

import at_receipts  # noqa: E402
import closure_record  # noqa: E402
import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import receipts as receipts_module  # noqa: E402
import receipt_store  # noqa: E402

INTERFACE = "ItemReceipts"
ORIGIN = "code_host_run"
ISSUER = "governor"
PROVIDER = "code_host_run"
#: At most this many item receipts are written per tick.
MAX_PER_TICK = 40
#: The owner's rule is one item of its own, named this way in the Proof section.
RULE_KEY = "RULE"

REASONS = {
    "no_code_host": "no code host is built, so no merge can be read back",
    "ticket_missing": "the store holds no such ticket",
    "not_landed": "the ticket's branch has not landed: no merge to read back",
    "pr_unreadable": "the ticket's pull request could not be read",
    "head_unreadable": "the base branch's head could not be read",
    "landed_unknown": "no landed tree is recorded for the ticket's base",
    "acceptance_unreadable": "the ticket's acceptance text could not be read",
    "proof_unknown_item": "a Proof line names an item the ticket does not have",
    "proof_empty": "a Proof line names no test and no AT",
    "proof_missing": "an item has no Proof line",
    "proof_unknown_form": "a Proof value is neither a test node nor an AT id",
    "test_missing": "a named test is not in the commit, in file, class or method",
    "test_outside": "a named test's file is outside the suites a required job runs",
    "at_unknown": "a named AT is not in the registry at the commit",
    "at_partial": "a named AT's parts are not all proven",
    "suite_unreadable": "the suites a required job runs could not be read",
    "registry_unreadable": "the AT registry at the commit could not be read",
    "proof_changed": "the tree's receipt was made against another Proof, and the "
                     "store holds one passed row per item and tree",
    "receipt_unprovable": "the item was proven and the receipt was refused",
}

#: `1:` or `RULE:` at the start of a Proof line.
_PROOF_LINE = re.compile(r"^\s*(?P<item>[0-9]{1,3}|RULE)\s*:\s*(?P<value>.*)$",
                         re.IGNORECASE)
#: An AT id: upper case with at least one dash-ish part (`STO-4`, `per-id table`
#: is a registry alias, never a Proof value).
_AT_ID = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+$")


def _reason(code, subject="", detail=""):
    if code not in REASONS:
        raise ValueError("%r is not an item_receipts reason; known: %s"
                         % (code, ", ".join(sorted(REASONS))))
    return {"call": "item_receipts", "code": code, "subject": str(subject)[:200],
            "detail": str(detail)[:600], "text": REASONS[code]}


# ---------------------------------------------------------------------------
# The ticket's words: closure's own parser, then the Proof section.
# ---------------------------------------------------------------------------

def items_of(body, rule=None):
    """`([{"item","number","text"}], why)`: the items closure binds, in its order.

    The item whose words are the owner's rule is tagged `RULE` (and keeps its
    number, so a Proof line may name either); a rule the ticket's text does not
    carry is prepended, as `closure_record` prepends it.
    """
    parsed = closure_record.parse_acceptance(body)
    if not parsed.get("ok"):
        return None, _reason("acceptance_unreadable",
                             parsed.get("code", ""), parsed.get("detail", ""))
    items = [{"item": "A%d" % number, "number": number,
              "text": closure_record.canonical_text(text)}
             for number, text in enumerate(parsed["items"], 1)]
    if rule:
        words = closure_record.canonical_text(rule)
        tagged = [one for one in items if words and one["text"] == words]
        if tagged:
            for one in tagged:
                one["item"] = RULE_KEY
        elif words:
            items = [{"item": RULE_KEY, "number": None, "text": words}] + items
    return items, None


def nodes_for(entry, proof):
    """The Proof nodes of one item: its own number's lines, and `RULE`s if it is."""
    nodes = list((proof.get("lines") or {}).get(entry.get("number"), []))
    if entry.get("item") == RULE_KEY:
        nodes = list(proof.get("rule") or []) + nodes
    return list(dict.fromkeys(nodes))


def _proof_section(body):
    """The Proof section's lines, or None when the body has no such heading."""
    text = closure_record.canonical_text(closure_record.plain_text(body))
    lines = text.split("\n") if text else []
    start = None
    for index, line in enumerate(lines):
        head = closure_record.heading_of(line)
        if not head:
            continue
        title = re.sub(r"[*_`]", "", (head[1] or "").strip().rstrip(":").lower())
        if title == "proof":
            start = index
            break
    if start is None:
        return None
    level = closure_record.heading_of(lines[start])[0]
    out = []
    for line in lines[start + 1:]:
        head = closure_record.heading_of(line)
        if head and head[0] <= level:
            break
        out.append(line)
    return out


def proof_of(body):
    """`{"lines": {1: [nodes]}, "rule": [nodes], "problems": [...]}`."""
    lines = _proof_section(body)
    out = {"lines": {}, "rule": [], "problems": []}
    if lines is None:
        return out
    for line in lines:
        if not line.strip():
            continue
        match = _PROOF_LINE.match(line)
        if not match:
            out["problems"].append(_reason("proof_unknown_form", line.strip(),
                                           "a Proof line is '<item>: <node>'"))
            continue
        key = match.group("item").upper()
        values = [one.strip() for one in match.group("value").split(",")]
        values = [one for one in values if one]
        if not values:
            out["problems"].append(_reason("proof_empty", key, ""))
            continue
        if key == RULE_KEY:
            out["rule"].extend(values)
            continue
        number = int(key)
        out["lines"].setdefault(number, []).extend(values)
    return out


def node_kind(value):
    """`test`, `at`, or None: a node id carries `::` or a path; an AT is upper case."""
    text = str(value or "").strip()
    if not text:
        return None
    if "::" in text or text.endswith(".py") or "/" in text:
        return "test"
    if _AT_ID.match(text):
        return "at"
    return None


# ---------------------------------------------------------------------------
# The commit: what a node names, read from the blob.
# ---------------------------------------------------------------------------

def _blob_text(host, head, path):
    try:
        raw = host.read_blob(head, path)
    except ifc.InterfaceRefused:
        return None
    try:
        return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    except UnicodeDecodeError:
        return None


def test_problem(host, head, node, dirs):
    """`(code, detail)` for a test node that is not at the commit, or `(None, "")`."""
    path, *segments = [one.strip() for one in str(node).split("::")]
    names = [part for segment in segments for part in segment.split(".") if part]
    if not path:
        return "proof_unknown_form", "a test node names no file"
    if not any(path == suite or path.startswith(suite + "/") for suite in dirs):
        return "test_outside", "%s is not in a suite a required job runs" % (path,)
    text = _blob_text(host, head, path)
    if text is None:
        return "test_missing", "%s is not in the commit" % (path,)
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return "test_missing", "%s does not parse: %s" % (path, exc.msg)
    scope = tree.body
    for name in names:
        if not name:
            continue
        found = None
        for one in scope:
            if isinstance(one, (ast.ClassDef, ast.FunctionDef,
                                ast.AsyncFunctionDef)) and one.name == name:
                found = one
                break
        if found is None:
            return "test_missing", "%s does not name %r" % (node, name)
        scope = getattr(found, "body", [])
    return None, ""


def at_problem(host, head, at_id, dirs):
    """`(code, detail)` for an AT id that is not proven at the commit, or `(None, "")`."""
    entries, why = at_receipts.registry(host, head)
    if why is not None:
        return "registry_unreadable", why["detail"] or why["text"]
    row = entries.get(at_id)
    if not isinstance(row, dict):
        return "at_unknown", "%s is not in the registry at %s" % (at_id, head[:12])
    rows, skipped = at_receipts.eligible({at_id: row}, dirs)
    if not rows:
        return "at_partial", "%s: %s" % (at_id, {key: value
                                                for key, value in skipped.items()
                                                if value})
    problem, detail = (None, "")
    for node in rows[0]["tests"]:
        problem, detail = test_problem(host, head, node, dirs)
        if problem is not None:
            return problem, detail
    return None, ""


def check_nodes(host, head, nodes, dirs):
    """`(code, detail)` for the first node that cannot be proven, or `(None, "")`."""
    if not nodes:
        return "proof_missing", "no Proof line names a test"
    for node in nodes:
        kind = node_kind(node)
        if kind == "test":
            problem, detail = test_problem(host, head, node, dirs)
        elif kind == "at":
            problem, detail = at_problem(host, head, node, dirs)
        else:
            problem, detail = "proof_unknown_form", str(node)
        if problem is not None:
            return problem, detail
    return None, ""


def proof_hash(nodes):
    """The artifact hash one item's receipt carries: the Proof nodes, canonically."""
    body = {"proof": sorted(str(one) for one in nodes or ())}
    return receipt_store.exact_hash(json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


# ---------------------------------------------------------------------------
# The ticket: landed, then proven.
# ---------------------------------------------------------------------------

def _ticket_row(conn, ticket):
    try:
        return conn.execute("SELECT key, branch, pr_number FROM tickets "
                            "WHERE key=?", (ticket,)).fetchone()
    except Exception:                              # noqa: BLE001 - named
        return None


def landed(governor, ticket, at=None):
    """`(answer, why)`: the ticket's branch is landed, and the tree it landed on."""
    host = getattr(governor, "code_host", None)
    if host is None:
        return None, _reason("no_code_host", str(ticket))
    conn = governor.store().connection()
    row = _ticket_row(conn, str(ticket))
    if row is None:
        return None, _reason("ticket_missing", str(ticket))
    branch = str(row["branch"] or "").strip()
    if not branch:
        return None, _reason("not_landed", str(ticket), "the ticket names no branch")
    target, why = at_receipts.target_for(governor, str(ticket))
    if why is not None:
        return None, why
    number = row["pr_number"]
    state = ""
    if number is not None:
        try:
            view = host.pr_state(int(number))
        except ifc.InterfaceRefused as exc:
            return None, _reason("pr_unreadable", str(number),
                                 "%s: %s" % (exc.code, exc.detail or ""))
        if str(getattr(view, "head_ref", "")) != branch:
            return None, _reason("not_landed", str(ticket),
                                 "PR %s is not the branch %s"
                                 % (number, branch))
        state = str(getattr(view, "state", "") or "")
        if state.lower() != "merged":
            return None, _reason("not_landed", branch, "the PR is %r" % (state,))
    else:
        # no PR number on the ticket's record: the host's own answer that the
        # base contains the branch's head is the merge read back
        try:
            head_now = host.read_head(branch)
            compared = host.compare(str(target.base_ref), branch)
        except ifc.InterfaceRefused as exc:
            return None, _reason("pr_unreadable", branch, "%s: %s"
                                 % (exc.code, exc.detail or ""))
        if getattr(compared, "ahead", None) != 0:
            return None, _reason("not_landed", branch,
                                 "the base does not contain %s"
                                 % (str(head_now)[:12],))
    head, why = at_receipts._head(host, str(target.base_ref))
    if why is not None:
        return None, why
    record = at_receipts.landed(conn, str(target.repo), str(target.base_ref))
    if not record or not record.get("tree"):
        return None, _reason("landed_unknown",
                             "%s@%s" % (target.repo, target.base_ref))
    if record.get("head") != head:
        # the record is of another head than the base states now: observe first
        return None, _reason("landed_unknown", head,
                             "the record names %s"
                             % (str(record.get("head"))[:12],))
    return {"ticket": str(ticket), "branch": branch,
            "number": int(number) if number is not None else None,
            "repo": str(target.repo), "base_ref": str(target.base_ref),
            "head": head, "tree": str(record.get("tree")),
            "run": str(record.get("run") or ""),
            "verdict": str(record.get("verdict") or "")}, None


def proof_hash_of(body):
    """`(lines, rule)` from a body: the Proof nodes per item number and for RULE."""
    proof = proof_of(body)
    return proof


def passed_receipt(conn, ticket, text, tree):
    """The one passed row `closure_record._bind` would bind, or None."""
    key = closure_record.canonical_text(text)
    try:
        rows = conn.execute(
            "SELECT id, acceptance_item, artifact_hash FROM receipts WHERE "
            "ticket_key=? AND terminal_status='passed' AND tree_hash=? "
            "ORDER BY rowid", (str(ticket), str(tree))).fetchall()
    except Exception:                              # noqa: BLE001 - named by caller
        return None
    for row in rows:
        if closure_record.canonical_text(row["acceptance_item"]) == key:
            return dict(row)
    return None


def _body(governor, ticket):
    """The ticket's description, as the tracker holds it now."""
    tracker = getattr(governor, "tracker", None)
    if callable(tracker):
        tracker = tracker()
    if tracker is None:
        tracker = getattr(getattr(governor, "adapters", None), "tracker", None)
    if tracker is None:
        return None, _reason("acceptance_unreadable", str(ticket),
                             "no tracker adapter is built")
    try:
        view = tracker.read_ticket(str(ticket))
    except ifc.InterfaceRefused as exc:
        return None, _reason("acceptance_unreadable", str(ticket),
                             "%s: %s" % (exc.code, exc.detail or ""))
    body = getattr(view, "body", None)
    if not isinstance(body, str) or not body.strip():
        return None, _reason("acceptance_unreadable", str(ticket),
                             "the ticket states no text")
    return body, None


def _rule_of(governor, items):
    """The owner's rule, only when the ticket's own text carries its words.

    The register holds no ticket on a ruling, so the one honest link is the
    words themselves: an owner-authored definitional ruling whose
    `acceptance_text` is one of the ticket's items, compared exactly (the
    comparison `closure_record` makes when it decides whether to prepend the
    rule). A rule the ticket's text does not carry is the closer's to pass
    (`issue(..., rule=...)`), never this stage's to guess.
    """
    try:
        import definitional
        conn = governor.store().connection()
        rows = conn.execute(
            "SELECT d.ruling_id AS id, d.owner_verbatim AS words "
            "FROM definitional_rulings d JOIN rulings r ON r.id=d.ruling_id "
            "WHERE r.author_kind='owner' ORDER BY d.rowid DESC").fetchall()
    except Exception:                              # noqa: BLE001 - no rule
        return None
    texts = {one["text"] for one in items or ()}
    for row in rows:
        words = closure_record.canonical_text(row["words"])
        if words in texts:
            return words
    return None


def items_for(governor, ticket, rule=None):
    """Read-only: every item, its proof, its problem, and the receipt it has."""
    host = getattr(governor, "code_host", None)
    if host is None:
        return None, _reason("no_code_host", str(ticket))
    answer, why = landed(governor, str(ticket))
    if why is not None:
        return None, why
    body, why = _body(governor, str(ticket))
    if why is not None:
        return None, why
    items, why = items_of(body)
    if why is not None:
        return None, why
    rule = rule or _rule_of(governor, items)
    items, why = items_of(body, rule)
    if why is not None:
        return None, why
    proof = proof_of(body)
    required, why = receipts_module._required(host, answer["base_ref"])
    if why is not None:
        return None, _reason("suite_unreadable", why.get("subject", ""),
                             why.get("detail", ""))
    dirs, why = _suites(governor, host, answer["head"], required)
    if why is not None:
        return None, why
    conn = governor.store().connection()
    out, named = [], []
    for one in items:
        nodes = nodes_for(one, proof)
        problem, detail = check_nodes(host, answer["head"], nodes, dirs)
        row = passed_receipt(conn, answer["ticket"], one["text"], answer["tree"])
        if row is not None and problem is None \
                and row["artifact_hash"] != proof_hash(nodes):
            problem, detail = ("proof_changed",
                               "the receipt names another Proof")
        out.append({"item": one["item"], "number": one["number"],
                    "text": one["text"], "proof": list(nodes),
                    "receipt": row["id"] if row is not None else None,
                    "problem": problem, "detail": detail})
        if problem is not None:
            named.append(_reason(problem,
                                 "%s %s" % (one["item"], answer["ticket"]),
                                 detail))
    result = {"ticket": answer["ticket"], "tree": answer["tree"],
              "head": answer["head"], "run": answer["run"],
              "verdict": answer["verdict"], "items": out,
              "proof_problems": proof["problems"], "named": named}
    if answer["verdict"] != "passed":
        result["named"].append(_reason(
            "proof_missing", answer["ticket"],
            "the landed head is not green (%s)" % (answer["verdict"]
                                                   or "unobserved",)))
    return result, None


def _suites(governor, host, head, required=None):
    """The suite directories, from the head's own inventory and workflows."""
    if required is None:
        required, why = receipts_module._required(host, head)
        if why is not None:
            return None, _reason("suite_unreadable", why.get("subject", ""),
                                 why.get("detail", ""))
    dirs, why = at_receipts.suites_of(host, head, required)
    if why is not None:
        return None, _reason("suite_unreadable", why.get("subject", ""),
                             why.get("detail", ""))
    return dirs, None


def issue(governor, ticket, at=None, after_item=None, rule=None,
          budget=None):
    """One ticket's item receipts; `(answer, why)`.

    `after_item` is the kill seam: it runs after each write, so a kill there
    leaves the items written so far and the next tick covers them and writes the
    rest. `budget` is the tick's remaining writes; `answer["remaining"]` is what
    is left of it.
    """
    host = getattr(governor, "code_host", None)
    if host is None:
        return None, _reason("no_code_host", str(ticket))
    answer, why = landed(governor, str(ticket))
    if why is not None:
        return None, why
    body, why = _body(governor, str(ticket))
    if why is not None:
        return None, why
    items, why = items_of(body)
    if why is not None:
        return None, why
    rule = rule or _rule_of(governor, items)
    items, why = items_of(body, rule)
    if why is not None:
        return None, why
    proof = proof_of(body)
    budget = MAX_PER_TICK if budget is None else int(budget)
    body_out = {"ticket": answer["ticket"], "tree": answer["tree"],
                "head": answer["head"], "run": answer["run"],
                "verdict": answer["verdict"], "items": [], "issued": [],
                "covered": [], "named": [], "deferred": [],
                "remaining": budget}
    if answer["verdict"] != "passed":
        body_out["state"] = "not_green"
        body_out["named"].append(_reason(
            "proof_missing", answer["ticket"],
            "the landed head is not green (%s)" % (answer["verdict"],)))
        return body_out, None
    required, why = receipts_module._required(host, answer["base_ref"])
    if why is not None:
        return None, _reason("suite_unreadable", why.get("subject", ""),
                             why.get("detail", ""))
    dirs, why = _suites(governor, host, answer["head"], required)
    if why is not None:
        return None, why
    ledger = governor.store()
    store = receipt_store.ReceiptStore(ledger)
    conn = ledger.connection()
    for one in items:
        nodes = nodes_for(one, proof)
        problem, detail = check_nodes(host, answer["head"], nodes, dirs)
        entry = {"item": one["item"], "text": one["text"],
                 "proof": list(nodes), "problem": problem,
                 "detail": detail, "receipt": None}
        body_out["items"].append(entry)
        if problem is not None:
            body_out["named"].append(_reason(
                problem, "%s %s" % (one["item"], answer["ticket"]), detail))
            continue
        have = passed_receipt(conn, answer["ticket"], one["text"],
                              answer["tree"])
        if have is not None:
            if have["artifact_hash"] != proof_hash(nodes):
                entry["problem"] = "proof_changed"
                entry["detail"] = "the receipt names another Proof"
                body_out["named"].append(_reason(
                    "proof_changed", "%s %s" % (one["item"], answer["ticket"]),
                    entry["detail"]))
                continue
            entry["receipt"] = have["id"]
            body_out["covered"].append(have["id"])
            continue
        if budget <= 0:
            body_out["deferred"].append(one["item"])
            continue
        receipt_id = "R-IT-%s-%s-%s" % (
            at_receipts.slug(answer["ticket"]), at_receipts.slug(one["item"]),
            answer["tree"][:12])
        receipt = ifc.Receipt(
            receipt_id=receipt_id, ticket_key=answer["ticket"],
            acceptance_item=one["text"],
            assignment_id="landed:%s" % (answer["head"][:12],),
            provider_kind=PROVIDER, provider_id=answer["run"] or "landed",
            origin=ORIGIN, input_hash=answer["head"],
            artifact_hash=proof_hash(nodes), tree_hash=answer["tree"],
            observed_tree_hash=answer["tree"], terminal_status="passed",
            verified_tree=answer["tree"], issued_by=ISSUER,
            issued_at=clock.now(at), usage_state="unknown", usage_id=None)
        try:
            stored = store.issue(receipt)
        except ifc.InterfaceRefused as exc:
            body_out["named"].append(_reason(
                "receipt_unprovable", receipt_id, "%s: %s"
                % (exc.code, exc.detail or "")))
            continue
        budget -= 1
        entry["receipt"] = stored.receipt_id
        body_out["issued"].append(stored.receipt_id)
        if after_item is not None:
            after_item(entry)
    body_out["remaining"] = budget
    body_out["state"] = "issued"
    return body_out, None


def stage(governor, report=None, at=None, after_item=None):
    """One tick's item receipts for every ticket whose branch has landed."""
    host = getattr(governor, "code_host", None)
    if host is None:
        return {"state": "absent", "code": "no_code_host", "tickets": [],
                "issued": [], "covered": [], "named": [], "deferred": [],
                "items": 0}
    conn = governor.store().connection()
    try:
        rows = list(conn.execute(
            "SELECT key FROM tickets WHERE branch IS NOT NULL AND branch != '' "
            "ORDER BY key"))
    except Exception as exc:                       # noqa: BLE001 - named
        return {"state": "refused", "code": "ticket_missing",
                "detail": str(exc)[:200], "tickets": [], "issued": [],
                "covered": [], "named": [], "deferred": [], "items": 0}
    body = {"state": "read", "code": None, "tickets": [], "issued": [],
            "covered": [], "named": [], "deferred": [], "items": 0}
    budget = MAX_PER_TICK
    for row in rows:
        ticket = str(row["key"])
        entry = {"ticket": ticket, "state": None, "code": None,
                 "issued": [], "covered": [], "named": [], "deferred": []}
        body["tickets"].append(entry)
        answer, why = issue(governor, ticket, at=at, after_item=after_item,
                            budget=budget)
        if why is not None:
            entry.update(state="not_landed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            continue
        budget = answer.get("remaining", budget)
        for key in ("issued", "covered", "deferred"):
            entry[key] = answer.get(key) or []
            body[key].extend(entry[key])
        entry["named"] = answer.get("named") or []
        body["named"].extend(entry["named"])
        entry["state"] = answer["state"]
        entry["tree"] = answer.get("tree")
        body["items"] += len(answer.get("items") or ())
    return body
