"""`bar.decide`: the one shipped function that READS everything the verdict needs.

`evaluator.evaluate` is pure: it refuses an input it was not given. This module is
where the inputs come from, and it is the only place they are assembled, so the
suite and the CLI drive the same function the governor drives:

  * **the diff** from the host (`changed_paths`), and the one path in it a required
  job runs or reads (`pipeline_edit`, MRG-1) — read from the base's own files;
  * **the tested tree** from the train's batch record or the sprint A/B record;
  * **the receipts** from the receipt store;
  * **the rulings** from the grant register (`decisions.in_scope` matches them);
  * **the accounts** from the project config;
  * **the head's texts** — the commit message, the PR's title and its body — from
    the host. A comment is never one of them.

Each reader that does not answer leaves its input *absent*, and `evaluate` then
gives that input's own code (`diff_unread`, `tree_unread`, `receipts_unread`,
`check_authors_unread`, `texts_unread`). "Read and empty" is handed in as an empty
value and is not the same thing.
"""
import os
import re
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import bar_evaluator as evaluator  # noqa: E402
import evidence  # noqa: E402
import inventory as inventory_module  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Decide"
#: "Not given" and "not read" are one value the verdict refuses by name.
UNSET = evaluator.UNSET
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-cfg-2-every-input-read",)


class Stores(NamedTuple):
    """Everything beside the host a decision reads, each optional by design.

    `None` means "this deployment did not read it", and the verdict then refuses
    that input by name. `()` or `{}` means "read, and empty", which is a value.
    """

    diff: object = None            # callable(base, head) -> paths, or a tuple
    tested_tree: object = None     # a tree id, or callable(pr) -> tree id
    receipts: object = None        # callable(pr) -> iterable of problems
    rulings: object = None         # callable() -> iterable of scopes/rulings
    accounts: object = None        # callable() -> mapping, or a mapping
    texts: object = None           # callable(pr) -> iterable of (source, text)
    check_authors: object = None   # callable(pr) -> mapping name -> account
    expected_contains: bool = False
    sprint: str = ""
    registered_branch: str = ""


class Decision(NamedTuple):
    """The verdict, the read it was decided on, and what could not be read."""

    verdict: object
    read: object
    unread: tuple = ()
    inventory: object = None

    @property
    def approved(self):
        return bool(getattr(self.verdict, "approved", False))

    @property
    def codes(self):
        return list(getattr(self.verdict, "codes", ()))

    def as_dict(self):
        return {"approved": self.approved, "codes": self.codes,
                "unread": list(self.unread),
                "verdict": None if self.verdict is None
                else self.verdict.as_dict(),
                "inventory": None if self.inventory is None
                else self.inventory.as_dict()}


def _call(reader, *args):
    """`(value, why)`: a reader that does not answer leaves its input absent."""
    if reader is None:
        return None, "not given"
    try:
        value = reader(*args) if callable(reader) else reader
    except Exception as exc:                       # noqa: BLE001 - one refusal
        return None, getattr(exc, "code", None) or type(exc).__name__
    if value is None:
        return None, "the reader answered nothing"
    return value, ""


LISTS = ("agent", "owner", "governor")
#: A step PR's own tier declaration, in the head's texts (the plan's R13: each
#: step PR pre-registers what it changes); the diff decides the truth, so an
#: under-declared line is what `tier_retiered` names.
DECLARED = re.compile(r"(?im)^\s*tier\s*:\s*(T[0-3])\b")
#: The two diff terms no path list states: the step PR declares them (plan 3.3,
#: S8: "data and undo cost are caller-stated"); `tier` gives an absent one T3.
DATA_LINE = re.compile(r"(?im)^\s*data\s*:\s*([a-z_]+)\s*$")
UNDO_LINE = re.compile(r"(?im)^\s*undo\s*:\s*([<>=0-9._]+|not_undoable)\s*$")


def _declaration(texts):
    """The rows the head's texts declare: tier, and the diff terms it states."""
    found = {}
    for _source, text in texts or ():
        body = str(text or "")
        for hit in DECLARED.finditer(body):
            found["tier"] = hit.group(1).upper()
        for hit in DATA_LINE.finditer(body):
            found["data"] = hit.group(1)
        for hit in UNDO_LINE.finditer(body):
            found["undo_hours"] = hit.group(1)
    return found


def _declared_tier(texts):
    """The last tier the head's texts declare, or None."""
    return _declaration(texts).get("tier")


def _accounts(stores):
    """(mapping, why, problems): given only when the reader answered a full map."""
    value, why = _call(stores.accounts)
    if value is None:
        return {}, why or "not given", ()
    if not isinstance(value, dict):
        return {}, "the accounts are not a mapping", ()
    problems, seen = [], {}
    for name in LISTS:
        listed = value.get(name)
        if not isinstance(listed, (list, tuple)) or not listed:
            problems.append(refusal.make("accounts_unread", name,
                                         "the project's %r list is absent" % name))
            continue
        for account in listed:
            text = str(getattr(account, "id", account))
            if text in seen:
                if seen[text] != name and not any(
                        one.code == "account_ambiguous" and one.subject == text
                        for one in problems):
                    problems.append(refusal.make(
                        "account_ambiguous", text,
                        "in the %r list and in the %r list" % (seen[text], name)))
                continue
            seen[text] = name
    return value, "", tuple(problems)


def _contains(host, pr, want_tree):
    """Does the head contain its base? Only a stated True or False counts."""
    if want_tree:
        return UNSET              # an admission is judged by the tree test
    reader = getattr(host, "compare", None)
    if not callable(reader):
        return UNSET
    try:
        answer = reader(pr.base_ref, pr.head_sha)
    except Exception:                              # noqa: BLE001 - not read
        return UNSET
    value = getattr(answer, "up_to_date", UNSET) if answer is not None else UNSET
    return value if isinstance(value, bool) else UNSET


def _check_authors(host, pr):
    """Who posted the checks on this head, as the host states it."""
    reader = getattr(host, "check_authors", None)
    if not callable(reader):
        return None
    try:
        return dict(reader(pr.head_sha) or {})
    except Exception:                              # noqa: BLE001 - not read
        return None


def _pipeline_edit(stock, diff):
    """The first changed path a required job runs or reads, or `None`.

    MRG-1: a PR that edits the required pipeline or a script it runs is refused
    on its own reason, whatever its jobs say. The set is read from the base's
    own files (`inventory.Inventory.called`), so a PR cannot drop itself from it.
    """
    if stock is None:
        return None
    required = getattr(stock, "called", None)
    if not callable(required):
        return None
    called = required()
    for path in diff or ():
        text = str(path).replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        if text in called:
            return str(path)
    return None


def read_all(host, number, stores=None, *, cfg=None):
    """Read every input once: the read, the bar cfg, what could not be read."""
    stores = stores if isinstance(stores, Stores) else Stores(**(stores or {}))
    cfg = dict(cfg or {})
    # MRG-3: a PR into `main` is judged by the tree test, so its trees are read
    # (the host's, or git's from the checkout); a step PR into a sprint branch is
    # judged by the compare, and a host that states no tree there is not asked
    want = ("head", "base", "merge") if stores.expected_contains else ()
    read = evidence.read(host, number, trees=want,
                         checkout=(cfg or {}).get("checkout"))
    pr = getattr(read, "pr", None)
    unread = []

    stock = None
    inventory_problems = ()
    if pr is not None:
        try:
            stock = inventory_module.read(host, pr.base_ref)
        except inventory_module.InventoryRefused as exc:
            if getattr(exc, "code", None) == "inventory_unreadable":
                # the host could not answer: unreadable, never "none required"
                inventory_problems = (refusal.make(
                    "inventory_unreadable", inventory_module.PATH,
                    getattr(exc, "detail", "") or str(exc)),)
            unread.append("inventory: %s" % (getattr(exc, "code", None)
                                             or type(exc).__name__))
        except Exception as exc:                   # noqa: BLE001
            unread.append("inventory: %s" % (getattr(exc, "code", None)
                                             or type(exc).__name__))

    bar = {"inventory": stock, "inventory_problems": inventory_problems}
    if pr is not None:
        diff, why = _call(stores.diff, pr.base_sha, pr.head_sha)
        if diff is not None:
            bar["diff_paths"] = tuple(diff)
            edit = _pipeline_edit(stock, diff)
            if edit is not None:
                bar["pipeline_edit"] = edit
        else:
            unread.append("diff: %s" % why)
        tested, why = _call(stores.tested_tree, pr)
        if tested is not None:
            bar["tested_tree"] = tested
        else:
            unread.append("tested_tree: %s" % why)
        receipts, why = _call(stores.receipts, pr)
        if receipts is not None:
            bar["receipts"] = (lambda _pr, _found=tuple(receipts): _found)
        else:
            unread.append("receipts: %s" % why)
        authors = None
        if stores.check_authors is not None:
            authors, why = _call(stores.check_authors, pr)
            if authors is None:
                unread.append("check_authors: %s" % why)
        else:
            authors = _check_authors(host, pr)
            if authors is None:
                unread.append("check_authors: the host states none")
        if authors is not None:
            bar["check_authors"] = dict(authors)
        texts, why = _call(stores.texts, pr)
        if texts is not None:
            bar["texts"] = tuple(texts)
            declared = _declaration(texts)
            if declared.get("tier"):
                bar["declared_tier"] = declared["tier"]
            if declared.get("data"):
                bar["diff_data"] = declared["data"]
            if declared.get("undo_hours"):
                bar["diff_undo"] = declared["undo_hours"]
        else:
            unread.append("texts: %s" % why)
    rulings, why = _call(stores.rulings)
    if rulings is not None:
        bar["rulings"] = tuple(rulings)
    accounts, why_accounts, account_problems = _accounts(stores)
    bar["accounts_given"] = why_accounts == "" and bool(accounts)
    bar["account_problems"] = account_problems
    bar["agent_accounts"] = tuple(accounts.get("agent") or ())
    bar["owner_accounts"] = tuple(accounts.get("owner") or ())
    bar["governor_accounts"] = tuple(accounts.get("governor") or ())
    read_contains = _contains(host, pr, bool(stores.expected_contains)) \
        if pr is not None else UNSET
    bar["expect_contains"] = bool(stores.expected_contains)
    bar["check_name"] = cfg.get("check_name", evaluator.CHECK_NAME)
    bar.update(cfg)
    # the host's own answer wins: a caller's `contains` is never a default that
    # says yes, and `None` is "not read"
    bar["contains"] = read_contains \
        if cfg.get("contains", UNSET) in (UNSET, None) else cfg["contains"]
    return read, bar, tuple(unread), stock


def decide(host, number, stores=None, *, cfg=None, waivers=None):
    """Read everything, then answer: the governor's, the suite's and the CLI's way."""
    read, bar, unread, stock = read_all(host, number, stores, cfg=cfg)
    verdict = evaluator.evaluate(read, bar)
    return Decision(verdict, read, unread, stock)


def from_host(host, pr):
    """The four host readers a decision needs, in one place (the governor's hook)."""
    def diff(base, head):
        # the request's number is known here, so a compare answer at its 300-file
        # cap is proved by the request's own file list (finding 16, r21)
        return host.changed_paths(base, head, number=getattr(pr, "number", None))

    def texts(pr_one):
        out = [("commit %s" % pr_one.head_sha[:12],
                host.commit_message(pr_one.head_sha))]
        title, body = host.pr_text(pr_one.number)
        out.append(("PR title", title))
        out.append(("PR body", body))
        return tuple(out)

    return {"diff": diff, "texts": texts}


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ["check"] + ARGV
    sys.exit(cli.main(ARGV))
