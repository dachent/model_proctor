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
host (`pr_state`), and **a merged PR's state is read through `bar/pr_words`** —
GitHub says `merged`, Bitbucket `MERGED`, and a word neither host uses is
neither. When the ticket records no number, the stage asks the host for the
**open** PRs of the branch first (`list_prs`, which answers open ones only) and
records the number it finds; when none is open it asks for the **merged** PRs of
exactly this branch and base (`list_merged_prs`: GitHub
`state=closed&head=<owner>:<branch>&base=…`, Bitbucket a `q` on the source
branch, the destination branch and `state="MERGED"`), so a PR opened and merged
between two ticks — or while the governor was down — is still found. Exactly one
that merged is the ticket's and is recorded; none is `not_landed`; more than one
is `pr_ambiguous`, named. A branch name used again by an older ticket does not
count: a merge older than the ticket's start, or one that does not contain the
ticket's own recorded head, is left out.

A merged PR's `merge_commit` may be stated **short** (Bitbucket: twelve
characters). The full commit is proved before anything is stored — the host
(`commit_of`) or the governor's checkout (`git rev-parse`) — so one commit never
becomes two, and the receipt's `input_hash`, the tree, the run's lookup and the
containment read all use the full one.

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
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE,
              os.path.join(os.path.dirname(_HERE), "bar")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import at_receipts  # noqa: E402
import closure_record  # noqa: E402
import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import pr_words  # noqa: E402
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
    "not_landed": "the ticket's branch has no merged pull request",
    "pr_unreadable": "the ticket's pull request could not be read",
    "pr_ambiguous": "more than one open pull request carries the branch",
    "pr_not_merged": "the ticket's own pull request is not merged",
    "merge_commit_unstated": "the pull request is merged and no landed commit "
                             "can be named for it",
    "not_in_base": "the merge is not in the base branch's present head",
    "head_unreadable": "the base branch's head could not be read",
    "landed_unknown": "no landed tree is recorded for the ticket's base",
    "commit_unreadable": "a shortened commit cannot be proved as the full one",
    "tree_unread": "a tree could not be proved for the commit",
    "run_missing": "no green run of the merge commit or its head",
    "acceptance_unreadable": "the ticket's acceptance text could not be read",
    "proof_unknown_item": "a Proof line names an item the ticket does not have",
    "proof_empty": "a Proof line names no test and no AT",
    "proof_missing": "an item has no Proof line",
    "proof_unknown_form": "a Proof value is neither a test node nor an AT id",
    "test_no_method": "a test node names a file or a class, not a method",
    "test_missing": "the host states no such file at the commit",
    "blob_unreadable": "a file at the commit could not be read, and it is not a 404",
    "test_skipped": "a named test is skipped: it proves nothing",
    "test_expected_failure": "a named test is expected to fail: it proves nothing",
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


def _orphans(items, proof):
    """The Proof lines that name no item of this ticket, and the Proof's own faults."""
    out = []
    numbers = {one.get("number") for one in items or () if one.get("number")}
    for number in sorted((proof.get("lines") or {})):
        if number not in numbers:
            out.append(_reason("proof_unknown_item", "item %d" % int(number),
                               "the ticket has no such acceptance item"))
    if (proof.get("rule") or []) and not any(one.get("item") == RULE_KEY
                                            for one in items or ()):
        out.append(_reason("proof_unknown_item", RULE_KEY,
                           "the ticket has no definitional ruling for a rule "
                           "item"))
    out.extend(proof.get("problems") or ())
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

def blob_text(host, head, path):
    """`(text, code, detail)`: the file at the commit, or why it cannot be read.

    Only the host's own 404 (`hosts.NotThere`) is an absence — `test_missing`. Any
    other failed read is `blob_unreadable`: a file this stage cannot read is not a
    file that is not there, and nothing is written on a guess.
    """
    import hosts as hosts_module
    try:
        raw = host.read_blob(head, path)
    except hosts_module.NotThere:
        return None, "test_missing", "%s is not in the commit %s" % (path, head[:12])
    except ifc.InterfaceRefused as exc:
        return None, "blob_unreadable", "%s: %s: %s" % (path, exc.code,
                                                       exc.detail or "")
    except Exception as exc:                       # noqa: BLE001 - unreadable
        return None, "blob_unreadable", "%s: %s" % (path, type(exc).__name__)
    try:
        return (raw.decode("utf-8") if isinstance(raw, (bytes, bytearray))
                else str(raw)), None, ""
    except UnicodeDecodeError:
        return None, "blob_unreadable", "%s is not UTF-8" % (path,)


#: A decorator that says the test does not run, or is expected to fail.
SKIP_NAMES = ("skip", "skipif", "skipunless")
XFAIL_NAMES = ("expectedfailure", "xfail")


def _decorator_problem(nodes):
    """`(code, detail)` for a skip/xfail decorator on one of these nodes."""
    for one in nodes:
        for decorator in getattr(one, "decorator_list", ()) or ():
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            name = ""
            if isinstance(target, ast.Attribute):
                name = target.attr
            elif isinstance(target, ast.Name):
                name = target.id
            name = name.lower()
            if name in SKIP_NAMES:
                return "test_skipped", "%s is decorated %s" % (
                    getattr(one, "name", "?"), name)
            if name in XFAIL_NAMES:
                return "test_expected_failure", "%s is decorated %s" % (
                    getattr(one, "name", "?"), name)
    return None, ""


def test_problem(host, head, node, dirs):
    """`(code, detail)` for a test node that proves nothing at the commit, or none.

    A node names a **method**: `file.py::method` or `file.py::Class.method`. A file
    alone, or a class alone, is refused by name (`test_no_method`); a method whose
    class or self carries a skip or an expected-failure decorator proves nothing
    (`test_skipped`, `test_expected_failure`).
    """
    path, *segments = [one.strip() for one in str(node).split("::")]
    names = [part for segment in segments for part in segment.split(".") if part]
    if not path:
        return "proof_unknown_form", "a test node names no file"
    if not names:
        return "test_no_method", "%s names no method" % (node,)
    if not any(path == suite or path.startswith(suite + "/") for suite in dirs):
        return "test_outside", "%s is not in a suite a required job runs" % (path,)
    text, code, detail = blob_text(host, head, path)
    if text is None:
        return code, detail
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return "blob_unreadable", "%s does not parse: %s" % (path, exc.msg)
    walked, scope = [], tree.body
    for name in names:
        found = None
        for one in scope:
            if isinstance(one, (ast.ClassDef, ast.FunctionDef,
                                ast.AsyncFunctionDef)) and one.name == name:
                found = one
                break
        if found is None:
            return "test_missing", "%s does not name %r" % (node, name)
        walked.append(found)
        scope = getattr(found, "body", [])
    last = walked[-1]
    if not isinstance(last, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return "test_no_method", "%s names a class, not a method" % (node,)
    code, detail = _decorator_problem(walked)
    if code is not None:
        return code, detail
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
    # the AT's own test *node ids*, each checked as a node (a method, unskipped)
    for part in row.get("parts") or ():
        for node in at_receipts._tests(part):
            problem, detail = test_problem(host, head, node, dirs)
            if problem is not None:
                return problem, "%s: %s" % (at_id, detail)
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
        return conn.execute("SELECT key, branch, pr_number, opened_at FROM tickets "
                            "WHERE key=?", (ticket,)).fetchone()
    except Exception:                              # noqa: BLE001 - named
        return None


def _open_pr(host, target, branch):
    """`(pr, why)`: the one **open** PR carrying the branch, or None.

    `list_prs` lists the open pull requests on both hosts, so an open PR is the
    only PR this stage can find by branch; two of them cannot be told apart
    (`pr_ambiguous`), and neither is guessed at.
    """
    try:
        listed = list(host.list_prs(str(target.base_ref)) or ())
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", str(branch), "%s: %s"
                             % (exc.code, exc.detail or ""))
    mine = [one for one in listed
            if str(getattr(one, "head_ref", "")) == str(branch)]
    if not mine:
        return None, None
    if len(mine) > 1:
        return None, _reason("pr_ambiguous", str(branch),
                             "open PRs %s carry it"
                             % ([getattr(one, "number", None) for one in mine],))
    number = getattr(mine[0], "number", None)
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None, _reason("pr_unreadable", str(branch),
                             "an open PR states no number")
    return mine[0], None


def _view(host, number):
    """`(PrView, why)` for one pull request."""
    try:
        return host.pr_state(int(number)), None
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", str(number), "%s: %s"
                             % (exc.code, exc.detail or ""))


def _full_commit(host, governor, rev):
    """`(sha, why)`: the **full** commit a (possibly shortened) revision names.

    Bitbucket states `merge_commit.hash` in twelve characters, GitHub in forty.
    A short spelling must never become a second commit: the host is asked first
    (`commit_of`), the governor's own checkout second (`git rev-parse`), and a
    revision neither proves is refused rather than stored.
    """
    rev = str(rev or "").strip()
    if re.fullmatch(r"[0-9a-f]{40}", rev):
        return rev, None
    handler = getattr(host, "commit_of", None)
    if callable(handler):
        try:
            full = handler(rev)
        except Exception:                          # noqa: BLE001 - the checkout may
            full = ""
        if isinstance(full, str) and re.fullmatch(r"[0-9a-f]{40}", full):
            return full, None
    checkout = receipts_module.checkout_of(governor)
    if checkout:
        out, _why = receipts_module._git(checkout, "rev-parse", "--verify",
                                         str(rev) + "^{commit}")
        full = str(out or "").strip()
        if re.fullmatch(r"[0-9a-f]{40}", full):
            return full, None
    return None, _reason("commit_unreadable", rev,
                         "neither the host nor the checkout states a full commit")


def _merged_prs(governor, host, target, branch, recorded_head=None, start=None):
    """`(rows, why)`: merged PRs of this branch into this base, narrowed to this ticket.

    A branch name used again by an older ticket must not count: a merge older
    than the ticket's start, or one that does not contain the ticket's own
    recorded head, is left out. The host answers the list (both adapters page it
    fully) and every row is read back, so its merge commit is the host's.
    """
    reader = getattr(host, "list_merged_prs", None)
    if not callable(reader):
        return None, _reason("pr_unreadable", str(branch),
                             "the host cannot list merged pull requests")
    try:
        found = list(reader(str(target.base_ref), str(branch)) or ())
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", str(branch), "%s: %s"
                             % (exc.code, exc.detail or ""))
    kept, dropped = [], {"time_unstated": 0, "older": 0, "other": 0}
    for one in found:
        view = getattr(one, "view", None)
        if view is None or str(getattr(view, "head_ref", "")) != str(branch) \
                or str(getattr(view, "base_ref", "")) != str(target.base_ref):
            dropped["other"] += 1
            continue
        merged_at = str(getattr(one, "merged_at", "") or "")
        if start:
            merge_moment, start_moment = _moment(merged_at), _moment(start)
            if merge_moment is None or start_moment is None:
                # a time nobody can read cannot prove the merge is this
                # ticket's: left out as that, never as "older"
                dropped["time_unstated"] += 1
                continue
            if merge_moment < start_moment:
                dropped["older"] += 1
                continue
        merge = str(getattr(view, "merge_sha", "") or "")
        if recorded_head and merge:
            full, why = _full_commit(host, governor, merge)
            if why is not None:
                return None, why
            try:
                compared = host.compare(full, str(recorded_head))
            except ifc.InterfaceRefused as exc:
                return None, _reason("pr_unreadable", str(one.number),
                                     "%s: %s" % (exc.code, exc.detail or ""))
            if getattr(compared, "ahead", None) != 0:
                dropped["other"] += 1
                continue
        kept.append(one)
    return (kept, dropped), None


def _moment(text):
    """An ISO-8601 stamp as one aware datetime, or None; times, never strings.

    A host states a zoned stamp, an offset or a fraction; comparing the text
    would put a `+02:00` stamp on the wrong side of a `Z` one.
    """
    value = str(text or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(
        tzinfo=timezone.utc)


def _record(governor, ticket, number, at=None, replaced=False):
    """Write the number through the ledger's one writer; `(ok, why)`."""
    try:
        governor.store().record_pr(governor.store().connection(), str(ticket),
                                   int(number), at=clock.now(at),
                                   was_closed_unmerged=bool(replaced))
    except ifc.InterfaceRefused as exc:
        return False, _reason("pr_unreadable", str(ticket),
                              "the ticket's record refused the number: %s"
                              % (exc.code,))
    return True, None


def _page_unstated(governor, report, ticket, why, at=None):
    """One page: the host says merged, and no landed commit can be named.

    The condition is the ticket and the host's own words, so the same stall
    keeps one page (read back by key, never posted twice) and a different answer
    opens a new one.
    """
    import dispatch
    detail = str(why.get("detail") or "")[:300]
    text = ("%s stands still: %s. No item receipt can be issued for a landing "
            "nobody can name, so the ticket waits until the host states a merge "
            "commit or the base contains the pull request's head."
            % (ticket, detail))
    return dispatch.page_condition(
        governor, report, "merge_commit_unstated",
        [("ticket", str(ticket)), ("detail", detail[:120])], text, at)


def _left_out(counts):
    """The parenthetical of what the list left out, each by its own reason.

    A merge whose time the host never stated is **not** "older than the ticket":
    the reason is the one that applied, or the words would say something the
    host did not.
    """
    parts = []
    if counts.get("time_unstated"):
        parts.append("%d not stating a merge time" % counts["time_unstated"])
    if counts.get("older"):
        parts.append("%d older than the ticket" % counts["older"])
    if counts.get("other"):
        parts.append("%d not carrying this ticket's head" % counts["other"])
    total = sum(int(counts.get(key) or 0) for key in counts)
    if not total:
        return ""
    return " (%d left out: %s)" % (total, ", ".join(parts))


def _fast_forward(host, target, head_sha):
    """`(sha, why)`: the pull request's head when the base's head contains it.

    A fast-forward merge states no merge commit because the head **is** the
    commit the base took; `compare(base, head).ahead == 0` is that containment.
    A squash also states no merge commit, but its head is not in the base, so
    this answers `(None, None)` and the caller names the landing as unstated.
    """
    head_sha = str(head_sha or "").strip()
    if not head_sha:
        return None, None
    try:
        compared = host.compare(str(target.base_ref), head_sha)
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", head_sha,
                             "%s: %s" % (exc.code, exc.detail or ""))
    if getattr(compared, "ahead", None) != 0:
        return None, None
    return head_sha, None


def _take_merged(governor, host, target, branch, ticket, *, recorded_head=None,
                 start=None, replaced=False, at=None):
    """`(number, why)`: the one merged PR of this branch that is this ticket's."""
    answer, why = _merged_prs(governor, host, target, branch,
                              recorded_head=recorded_head, start=start)
    if why is not None:
        return None, why
    kept, dropped = answer
    if not kept:
        return None, _reason(
            "not_landed", str(branch),
            "no open PR carries it and no merged PR from it into the base is "
            "this ticket's%s" % (_left_out(dropped),))
    if len(kept) > 1:
        return None, _reason("pr_ambiguous", str(branch),
                             "%d merged PRs from it are candidates" % len(kept))
    number = int(kept[0].number)
    ok, why = _record(governor, ticket, number, at=at, replaced=replaced)
    if not ok:
        return None, why
    return number, None


def started_lanes(report):
    """The lanes this very tick started; a lane started now has no completion.

    The dispatch's own record names them. A lane that begins in this tick cannot
    have landed anything yet, so the host is not asked for its pull requests:
    that is one platform call per lane per tick spent on a question whose answer
    is "nothing".

    (The name is the lane the target names; a ticket with no target, or a tick
    with no dispatch, yields the empty set and changes nothing.)
    """
    out = set()
    for one in (getattr(report, "dispatch", None) or {}).get("started") or ():
        lane = str(one.get("lane") or "") if isinstance(one, dict) else ""
        if lane:
            out.add(lane)
    return out


def landed(governor, ticket, at=None, started=None):
    """`(answer, why)`: the ticket's branch is landed, and the merge it landed by.

    `started` is the set of lanes this tick started (`started_lanes`): for one of
    those, nothing of its own can have landed yet, so neither the open nor the
    merged pull requests are asked for and the ticket is `not_landed` by that
    fact alone, named as such.
    """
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
    start = str(row["opened_at"] or "")
    if number is None and started and str(getattr(target, "lane", "")) in started:
        return None, _reason(
            "not_landed", str(ticket),
            "the lane started in this tick: nothing of it can have landed yet, "
            "so its pull requests are asked for on a later tick")
    view = None
    if number is None:
        other, why = _open_pr(host, target, branch)
        if why is not None:
            return None, why
        if other is not None:
            number = int(other.number)
            ok, why = _record(governor, ticket, number, at=at, replaced=False)
            if not ok:
                return None, why
        else:
            # nothing open: ask the host for the merged PRs of this branch and
            # base (a PR merged between two ticks, or while the governor was down)
            number, why = _take_merged(governor, host, target, branch, ticket,
                                       start=start, at=at, replaced=False)
            if why is not None:
                return None, why
        view, why = _view(host, number)
    else:
        view, why = _view(host, number)
        if why is not None:
            return None, why
        if str(getattr(view, "head_ref", "")) != branch:
            return None, _reason("not_landed", str(ticket),
                                 "PR %s is not the branch %s" % (number, branch))
        if pr_words.closed_without_merge(view.state):
            # closed and never merged (GitHub closed, Bitbucket DECLINED or
            # SUPERSEDED): the one other PR from the branch replaces it, open
            # first, then the one merged PR that contains this PR's head
            other, why = _open_pr(host, target, branch)
            if why is not None:
                return None, why
            if other is not None:
                number = int(other.number)
                ok, why = _record(governor, ticket, number, at=at, replaced=True)
                if not ok:
                    return None, why
            else:
                number, why = _take_merged(
                    governor, host, target, branch, ticket,
                    recorded_head=str(getattr(view, "head_sha", "") or ""),
                    start=start, at=at, replaced=True)
                if why is not None:
                    return None, why
            view, why = _view(host, number)
    if why is not None:
        return None, why
    if str(getattr(view, "head_ref", "")) != branch:
        return None, _reason("not_landed", str(ticket),
                             "PR %s is not the branch %s" % (number, branch))
    if not pr_words.is_merged(view.state):
        return None, _reason("pr_not_merged", str(number),
                             pr_words.describe(view.state))
    merge = str(getattr(view, "merge_sha", "") or "")
    contained = False
    if not merge:
        # Bitbucket states no merge commit for a fast-forward (the head is the
        # commit the base took) and for a squash (a commit the pull request does
        # not name). `closed_by` is an **account**, not a commit, and is never
        # read as one: a head the base contains is the landed commit, and
        # anything else has no nameable landing — said in those words, and
        # paged to the owner (`stage`), because the ticket stands still.
        head_sha = str(getattr(view, "head_sha", "") or "")
        merge, why = _fast_forward(host, target, head_sha)
        if why is not None:
            return None, why
        if merge is None:
            return None, _reason(
                "merge_commit_unstated", str(number),
                "the host states pull request %s merged and states no merge "
                "commit, and the base branch's head does not contain its head "
                "(%s): the landed commit cannot be named"
                % (number, head_sha[:12] or "not stated"))
        contained = True
    # one spelling of one commit: Bitbucket states it in twelve characters, and
    # the host or the checkout must name the full one before anything is stored
    merge, why = _full_commit(host, governor, merge)
    if why is not None:
        return None, why
    # the merge is in the base branch's present head: a base moved back is not
    # landed, and neither is a merge the base no longer contains
    if not contained:
        try:
            compared = host.compare(str(target.base_ref), merge)
        except ifc.InterfaceRefused as exc:
            return None, _reason("pr_unreadable", str(number),
                                 "%s: %s" % (exc.code, exc.detail or ""))
        if getattr(compared, "ahead", None) != 0:
            return None, _reason("not_in_base", merge,
                                 "the base's head does not contain the merge (%s ahead)"
                                 % (getattr(compared, "ahead", "?"),))
    # **the ticket's own merge commit**, not the base's present head: a later
    # merge of anybody else must not move this ticket's tree (CLO-1 R11, "the
    # landed SHA"), and a closure record bound to it stays current
    required, why = receipts_module._required(host, str(target.base_ref))
    if why is not None:
        return None, _reason("suite_unreadable", why.get("subject", ""),
                             why.get("detail", ""))
    tree, why = _tree_of(host, governor, merge)
    if why is not None:
        return None, why
    run_id, basis, why = _evidence(host, governor, str(target.repo), merge,
                                   str(getattr(view, "head_sha", "") or ""),
                                   tree, required)
    if why is not None:
        return None, why
    return {"ticket": str(ticket), "branch": branch,
            "number": int(number), "merge": merge,
            "repo": str(target.repo), "base_ref": str(target.base_ref),
            "head": merge, "tree": tree, "run": run_id, "run_on": basis,
            "verdict": "passed"}, None


def _tree_of(host, governor, rev):
    """`(tree, why)` for one commit, through RECEIPT's own reader and checkout."""
    answer = receipts_module.tree_of(host, rev,
                                     checkout=receipts_module.checkout_of(
                                         governor))
    if not answer.tree:
        return None, _reason("tree_unread", rev, answer.why or "no tree")
    return answer.tree, None


def _evidence(host, governor, repo, merge, head, tree, required):
    """`(run_id, basis, why)`: the required run of the merge commit, or of the head.

    The verdict is the **merge commit's own** runs. A host that ran nothing on the
    merge commit itself but on the PR head counts that run **only when the two
    trees are equal** — the receipt then says `@pr_head` after the run id, because
    the tree, not the commit, is what a receipt verifies.
    """
    read_runs, why = receipts_module._runs(host, repo, merge)
    if why is None:
        chosen, red = receipts_module._verdict(read_runs, merge, required)
        if chosen is not None:
            return str(getattr(chosen, "run_id", "") or ""), "merge", None
    else:
        red = why
    if head and head != merge:
        head_tree, why_tree = _tree_of(host, governor, head)
        if why_tree is None and head_tree == tree:
            head_runs, why_runs = receipts_module._runs(host, repo, head)
            if why_runs is None:
                chosen, _red = receipts_module._verdict(head_runs, head, required)
                if chosen is not None:
                    return (str(getattr(chosen, "run_id", "") or ""), "pr_head",
                            None)
    return None, None, red or _reason(
        "run_missing", merge, "no green run of the merge commit or its head")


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


#: The one question every reader of "a passed receipt for this item" asks.
PROOF_CHANGED = "proof_changed"
#: The way out, so a ticket does not wait in silence on a Proof that moved.
PROOF_CHANGED_TEXT = (
    "the receipt of item %r was made for another Proof: set the ticket's Proof "
    "back to the nodes that receipt carries, or land the branch again so a "
    "receipt can be issued for the present Proof. The store holds one passed "
    "receipt per ticket, item and tree, so the same tree cannot be receipted "
    "twice")


def receipt_state(conn, ticket, text, tree, nodes):
    """`(row, problem)`: the item's passed row at this tree, and whether it still fits.

    `problem` is None when the row's `artifact_hash` is the present Proof's hash
    (`proof_hash(nodes)`), and `PROOF_CHANGED` when the Proof moved after the
    receipt. **Every** reader of "a passed receipt for this item" asks here —
    `closure_record._bind`, `closure_record.is_current`, `items_for`, `issue` —
    so a swapped Proof cannot close on the old row anywhere.
    """
    row = passed_receipt(conn, ticket, text, tree)
    if row is None:
        return None, None
    if row["artifact_hash"] != proof_hash(nodes):
        return row, PROOF_CHANGED
    return row, None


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
            "SELECT d.id AS id, d.owner_verbatim AS words "
            "FROM definitional_rulings d JOIN rulings r ON r.id=d.id "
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
    named.extend(_orphans(items, proof))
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
          budget=None, started=None):
    """One ticket's item receipts; `(answer, why)`.

    `after_item` is the kill seam: it runs after each write, so a kill there
    leaves the items written so far and the next tick covers them and writes the
    rest. `budget` is the tick's remaining writes; `answer["remaining"]` is what
    is left of it. `started` is `started_lanes(report)`: a lane started in this
    tick has nothing landed and no pull request is asked for.
    """
    host = getattr(governor, "code_host", None)
    if host is None:
        return None, _reason("no_code_host", str(ticket))
    answer, why = landed(governor, str(ticket), at=at, started=started)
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
    body_out["named"].extend(_orphans(items, proof))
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
        have, changed = receipt_state(conn, answer["ticket"], one["text"],
                                      answer["tree"], nodes)
        if have is not None:
            if changed is not None:
                entry["problem"] = changed
                entry["detail"] = PROOF_CHANGED_TEXT % (one["text"],)
                body_out["named"].append(_reason(
                    changed, "%s %s" % (one["item"], answer["ticket"]),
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
            provider_kind=PROVIDER,
            provider_id=(answer["run"] + ("@pr_head" if answer.get("run_on")
                                          == "pr_head" else "")) or "landed",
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
    started = started_lanes(report)
    for row in rows:
        ticket = str(row["key"])
        entry = {"ticket": ticket, "state": None, "code": None,
                 "issued": [], "covered": [], "named": [], "deferred": []}
        body["tickets"].append(entry)
        answer, why = issue(governor, ticket, at=at, after_item=after_item,
                            budget=budget, started=started)
        if why is not None:
            entry.update(state="not_landed", code=why["code"],
                         detail=why["detail"])
            body["named"].append(why)
            if why.get("code") == "merge_commit_unstated":
                # a landing nobody can name: the owner hears it once, on the
                # same condition every tick (one page, then read back)
                _page_unstated(governor, report, ticket, why, at)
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
