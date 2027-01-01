#!/usr/bin/env python3
"""LED-4#1, LED-2#5, LED-4#5: which of the twelve kinds a shipped path writes.

The clause (plan R24; `docs/traceability/at-registry.json`, parts LED-2#1,
LED-2#5, LED-4#3, LED-4#4, LED-4#5, LED-4#7, LED-4#8): *the governor is killed
after each kind of remote write and before its result row*. A node can only be
what the product reaches, so this file decides the rest of the lane, kind by
kind, in three groups — and the groups are read from the product's own source,
not written out a second time:

* **produced** — a module writes the intent (`<writer>.send(..., kind=<kind>)`)
  and a shipped entry point reaches it (the tick, a hook, a command). These are
  the kinds `test_crash_governor_producers` kills a process inside.
* **unreached** — a module writes the intent and no product module calls that
  writer: the code exists, no shipped path writes the kind. The call-site search
  that decides is here, so a caller added later is this node's red.
* **no writer** — nothing in `core/`, `packages/`, `scripts/`, `harnesses/`
  sends the kind at all. A raw write of the same remote object (an adapter call
  with a key and no intent) is named beside it and claimed as nothing.

The scan reads syntax: every `.send(...)`/`.begin(...)` whose `kind=` is a
string — or a module constant holding one — is a writer of that kind. Tests,
fixtures and stubs are left out (a fixture writing an intent is not a producer).

Run: python -m unittest test_crash_governor_table -v
"""
import ast
import sys
import unittest
import warnings
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import remote_writes  # noqa: E402
import state_schema  # noqa: E402

#: The product's twelve kinds, written out. A kind the vocabulary gains fails
#: `test_the_table_covers_the_product_s_own_list` until it is classified here.
KINDS = (
    "anchor_post",
    "approval",
    "comment",
    "custody_export",
    "field_write",
    "page",
    "plan_publish",
    "pr_merge",
    "pr_open",
    "prompt",
    "push",
    "status_write",
)

#: kind -> (the module that writes the intent, the entry point that reaches it,
#: every other module that writes the same kind). The first module is the one
#: `test_crash_governor_producers` kills a process inside.
PRODUCED = {
    "approval": ("packages/arguspilot/bar/approval.py",
                 "gov/bar_hook.py:1112 `approval.approve_one` in the tick's bar "
                 "stage",
                 ("packages/arguspilot/bar/approval.py",)),
    "comment": ("packages/arguspilot/gov/directive_writeback.py",
                "gov/tick.py's `directive_writeback.stage`",
                ("packages/arguspilot/gov/directive_writeback.py",
                 "packages/arguspilot/done_ask.py")),
    "page": ("packages/arguspilot/gov/pages.py",
             "gov/tick.py's `pages.page` (the release condition, the bar's page, "
             "the alarm)",
             ("packages/arguspilot/gov/pages.py",
              "packages/arguspilot/done_ask.py",
              "packages/arguspilot/closure_invalidate.py")),
    "plan_publish": ("core/plan_publish.py",
                     "gov/planner.py:989 `plan_publish.publish` in the tick's "
                     "planner stage",
                     ("core/plan_publish.py",)),
    "status_write": ("packages/arguspilot/bar/approval.py",
                     "gov/bar_hook.py `_findings` posts the council's findings "
                     "check in the tick's bar stage",
                     ("packages/arguspilot/bar/approval.py",
                      "packages/arguspilot/transition_wrapper.py")),
}

#: kind -> the module that writes the intent, and the call a shipped path would
#: have to make to reach it. `searched` is the search this lane ran; a hit in
#: the product tree means the kind has a producer and this node is red.
UNREACHED = {
    "field_write": {
        "writers": ("core/assignment.py", "packages/arguspilot/closure_record.py"),
        "searched": ("assignment.write(", "records.publish(", "_records.publish(",
                     "record.publish(", ".publish(record"),
        "detail": "core/assignment.py:530 (`assignment.write`) and "
                  "packages/arguspilot/closure_record.py:934 "
                  "(`ClosureRecord.publish`) write the intent; no product "
                  "module calls either",
    },
}

#: kind -> the raw write a reader may mistake for a producer, and nothing else.
NO_WRITER = {
    "anchor_post": "core/anchor.py:769 posts the anchor's comment with its key "
                   "straight on the adapter: no intent row",
    "custody_export": "the governor holds no custody adapter (`gov/wiring.py` "
                      "groups intents by `remote_writes.adapter_of`; a custody "
                      "key is sent to the tracker)",
    "pr_merge": "core/merge_train.py merges with git and pushes; no intent row "
                "names the merge — the batch record is gov/bar_hook.py's",
    "pr_open": "a lane opens its own pull request; the governor only adopts one "
               "(`ops adopt`)",
    "prompt": "a lane's prompt goes to the session host, not through the writer",
    "push": "core/merge_train.py:1328 pushes with git; no intent row names it",
}

#: The trees the scan reads: the product, never a test.
ROOTS = ("core", "packages", "scripts", "harnesses")


def product_files(repo=None):
    """Every product module the scan reads (tests, fixtures and stubs left out)."""
    root = Path(repo or _REPO)
    out = []
    for name in ROOTS:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            parts = path.relative_to(root).parts
            if any(part in ("tests", "fixtures", "stubs") for part in parts):
                continue
            if path.name.startswith("test_"):
                continue
            out.append(path)
    return out


def _constant(node, scope):
    """The string a `kind=` value stands for, or None when it is not one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        held = scope.get(node.id)
        if isinstance(held, ast.Constant) and isinstance(held.value, str):
            return held.value
    return None


def _module_constants(tree):
    """`NAME = "text"` at module level: the only dynamic kind form there is."""
    out = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name):
            out[target.id] = node.value
    return out


def writers_in(path, root=None):
    """`[(kind, module, lineno), ...]`: every writer send/begin one module makes."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if ".send(" not in text and ".begin(" not in text:
        return []                              # no writer call: nothing to parse
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(text)
    except SyntaxError:                        # a module the product cannot read
        return []
    where = str(Path(path).relative_to(Path(root or _REPO))).replace("\\", "/")
    scope = _module_constants(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in ("send",
                                                                   "begin"):
            continue
        for keyword in node.keywords:
            if keyword.arg != "kind":
                continue
            kind = _constant(keyword.value, scope)
            if kind is not None:
                found.append((kind, where, node.lineno))
    return found


def scan(repo=None):
    """kind -> sorted [(module, line), ...]: who writes each kind's intent row."""
    root = Path(repo or _REPO)
    out = {}
    for path in product_files(root):
        for kind, where, line in writers_in(path, root):
            out.setdefault(kind, set()).add("%s:%d" % (where, line))
    return {kind: sorted(rows) for kind, rows in out.items()}


def calls_wanted(needles, repo=None):
    """`[(needle, module), ...]`: a call site of a searched name in the product."""
    root = Path(repo or _REPO)
    out = []
    for path in product_files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in needles:
            if needle in text:
                out.append((needle, str(path.relative_to(root)).replace("\\",
                                                                       "/")))
    return out


_SKIP = ""


class TheTable(unittest.TestCase):
    """The twelve kinds, and the shipped path that writes each one."""

    def test_the_table_covers_the_product_s_own_list(self):
        frozen = set(state_schema.REMOTE_WRITE_KINDS)
        table = set(remote_writes.KIND_TABLE)
        self.assertEqual(frozen, table,
                         "the vocabulary and the one table disagree: %r"
                         % (sorted(frozen ^ table),))
        self.assertEqual(sorted(set(KINDS)), sorted(frozen),
                         "this node's list is not the product's: %r"
                         % (sorted(set(KINDS) ^ frozen),))
        named = set(PRODUCED) | set(UNREACHED) | set(NO_WRITER)
        self.assertEqual(sorted(named), sorted(frozen),
                         "a kind is in no group or in two: %r"
                         % (sorted(named ^ frozen),))
        groups = [set(PRODUCED), set(UNREACHED), set(NO_WRITER)]
        for index, one in enumerate(groups):
            for other in groups[index + 1:]:
                self.assertEqual(sorted(one & other), [],
                                 "a kind is classified twice: %r"
                                 % (sorted(one & other),))

    def test_every_writer_of_every_kind_is_the_set_this_table_names(self):
        """The product's own sends, module by module: both directions."""
        seen = scan()
        declared = {}
        for kind, entry in PRODUCED.items():
            declared[kind] = set(entry[2])
        for kind, entry in UNREACHED.items():
            declared[kind] = set(entry["writers"])
        for kind in NO_WRITER:
            declared[kind] = set()
        for kind in sorted(declared):
            modules = {one.rsplit(":", 1)[0] for one in seen.get(kind) or ()}
            with self.subTest(kind=kind):
                self.assertEqual(sorted(modules - declared[kind]), [],
                                 "the product writes %r in a module this table "
                                 "does not name" % (kind,))
                self.assertEqual(sorted(declared[kind] - modules), [],
                                 "this table names a writer of %r the product "
                                 "no longer has" % (kind,))

    def test_a_kind_a_shipped_path_cannot_reach_is_red_when_one_appears(self):
        """The unreached kinds: a caller anywhere in the product is this red.

        This is the whole of the clause's no-producer half: nobody wires
        `assignment.write` or `ClosureRecord.publish` into a shipped path
        without deleting this assertion first.
        """
        for kind, entry in sorted(UNREACHED.items()):
            with self.subTest(kind=kind):
                hits = calls_wanted(entry["searched"])
                self.assertEqual(hits, [],
                                 "kind %r has a caller now: %r" % (kind, hits))
                self.assertTrue(entry["detail"].strip(), kind)

    def test_a_kind_with_no_writer_has_a_send_site_nowhere(self):
        """`pr_open`, `push` and the rest: a send site anywhere is this red."""
        seen = scan()
        appeared = {kind: seen[kind] for kind in NO_WRITER if kind in seen}
        self.assertEqual(appeared, {},
                         "a writer appeared for kind(s) this lane holds as "
                         "unproduced: %r" % (appeared,))
        for kind in sorted(NO_WRITER):
            self.assertNotIn(kind, seen)
            self.assertTrue(NO_WRITER[kind].strip(), kind)

    def test_each_produced_kind_names_an_entry_point_and_its_own_module(self):
        seen = scan()
        for kind, (module, entry, writers) in sorted(PRODUCED.items()):
            with self.subTest(kind=kind):
                self.assertTrue((_REPO / module).is_file(), module)
                sites = seen.get(kind) or []
                self.assertTrue(sites, "%s writes no %r intent" % (module, kind))
                self.assertTrue(
                    any(one.startswith(module + ":") for one in sites),
                    "%r is written by %r, not by %s" % (kind, sites, module))
                self.assertIn(module, writers)
                self.assertTrue(entry.strip(), "the entry point is not named")


if __name__ == "__main__":
    unittest.main()
