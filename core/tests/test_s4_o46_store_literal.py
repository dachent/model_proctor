#!/usr/bin/env python3
"""S4-O46 (AJ-2): one store name, and every place that does not ask for it.

`state_service.store_path` is the one answer to "which store is in force"
(LED-1 R24). A product file that writes `control.db` as a path instead of
asking it can read or write the wrong file after a schema change -- the S4
review's AJ-2 -- so this one test scans the product files for the quoted
literal and holds every occurrence on a short list, each with its reason.

A reason is one of:

* the default's own home: `state_service.store_path` answers `<state>/control.db`
  when no record and no configuration name a store;
* a marker word: the incidents store's source is recorded as the word
  `control.db`, never opened by it;
* a fresh store a scene or a seed builds in a folder of its own, before any
  record can exist (a fixture's store, not the governor's);
* `ops.py init`: the store is created before there is a record to name it;
* the first install's configuration: it names the default store before the
  first record exists.

Run: python -m unittest test_s4_o46_store_literal -v
"""
import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

#: path -> why a quoted `control.db` there is not a store reader.
ALLOWED = {
    "core/state_service.py":
        "the fallback's own default: no record and no configuration name one",
    "core/incidents.py":
        "the incidents source's marker word, compared with the store's value",
    "core/incidents_migrate.py":
        "the incidents source's marker word",
    "core/incidents_store.py":
        "the incidents source's marker word",
    "core/state_schema.py":
        "the incidents source's vocabulary",
    "core/loop_state.py":
        "the loop's mode word (`control.db` mode), not a path",
    "core/outbound_gate.py":
        "a scene's own fresh store in a temporary folder",
    "core/plan_publish.py":
        "a seed document's own fresh store in a temporary folder",
    "core/plan_watch.py":
        "a seed document's own fresh store in a temporary folder",
    "core/receipt_store.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/gov/install_release.py":
        "the first install's configuration: it names the default store before "
        "the first record exists",
    "packages/arguspilot/ops.py":
        "`init` creates the store before a record names it",
    "packages/arguspilot/closure_drift.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/closure_invalidate.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/closure_record.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/closure_scope.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/council.py":
        "a scratch council run's own fresh store",
    "packages/arguspilot/done_ask.py":
        "a scene's own fresh store in a temporary folder",
    "packages/arguspilot/transition_wrapper.py":
        "a scene's own fresh store in a temporary folder",
}

LITERAL = re.compile(r"""["']control\.db["']""")


def product_files():
    """Every shipped file under core/ and packages/arguspilot/, tests excluded."""
    files = []
    for path in sorted((_REPO / "core").glob("*.py")):
        files.append(path)
    for path in sorted((_REPO / "packages" / "arguspilot").rglob("*.py")):
        parts = path.relative_to(_REPO).parts
        if "tests" in parts or "__pycache__" in parts:
            continue
        files.append(path)
    return files


def relative(path):
    return path.relative_to(_REPO).as_posix()


class StoreLiteral(unittest.TestCase):
    """Every quoted control.db is on the list, with its reason."""

    def test_only_the_listed_places_name_control_db(self):
        found = {}
        for path in product_files():
            text = path.read_text(encoding="utf-8")
            hits = [number for number, line in enumerate(text.splitlines(), 1)
                    if LITERAL.search(line)]
            if hits:
                found[relative(path)] = hits
        offenders = sorted(name for name in found if name not in ALLOWED)
        self.assertEqual(
            offenders, [],
            "product file(s) name control.db without asking "
            "state_service.store_path; add a reason to ALLOWED only for a "
            "default, a marker word or a scene's own store:\n"
            + "\n".join("%s:%s" % (name, found[name]) for name in offenders))
        stale = sorted(name for name in ALLOWED if name not in found)
        self.assertEqual(
            stale, [],
            "ALLOWED names no quoted control.db any more; drop the entry:\n"
            + "\n".join(stale))
        for name, why in ALLOWED.items():
            self.assertTrue(str(why).strip(), name)


if __name__ == "__main__":
    unittest.main()
