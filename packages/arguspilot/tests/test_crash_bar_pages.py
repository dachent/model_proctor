#!/usr/bin/env python3
"""MRG-3 and the page path's own hole: a page the owner must hear arrives once.

The four conditions the bar's own page path carries — a merge outside the train,
a merged side that cannot be read, a merge at a head the bar never evaluated,
and a withdrawal the host does not show gone — were all keyed with a **stem**
(`outside_train:<n>`, `outside_train:unreadable:<base>`, …), not with the `bvh:`
intent id `gov/pages.page` hands to `RemoteWriter.begin`. `begin` refused each
one (`INTENT_KEY_REQUIRED`) and `_page` swallowed the refusal, so the owner was
never told. Fifth node: a page that is refused is **named in the tick's report**
with its code — silence was the hole that hid all four.

Each node runs the shipped command (`gov/tick.py --config <file> --once`) over
the kit's world: the durable file tracker is the page writer's far side, and the
page's own comment (its key, its id) is what these nodes count. The bar's state
file is seeded with the fact an earlier tick would have written (`merged_from`,
`evaluated`, `pending_revokes`), so the condition itself is the tick's.

Run: python -m unittest test_crash_bar_pages -v
"""
import json
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core",
              _REPO / "core" / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402

import adapter_doubles  # noqa: E402
import platform_double  # noqa: E402

#: The base the bar judges and the train block names.
BASE = "integration/pages"
#: The ticket every page goes to (the kit's own).
PAGE_TICKET = adapter_doubles.TICKET
#: A head the platform double knows, and one it does not.
HEAD = platform_double.HEAD_SHA
OTHER = "a" * 40
#: The instants the far side states; the bar's own facts are seeded around them.
EARLY = "2026-12-01T00:00:00Z"
NEWS = "2026-12-27T00:00:00Z"
#: The keys the four conditions must carry: the code `_page_key` names.
CODES = ("outside_train_merge", "adapter_unknown", "merged_head_differs",
         "revoke_failed")


class PagesWorld(kit.World):
    """The kit's world with a bar over one base, and no open pull request.

    No open request means the train stage is idle and the tick's only activity is
    the page path this file reads; the base and the merged rows are the platform
    double's own file, seeded per node.
    """

    def write_config(self):
        body = super().write_config()
        state = platform_double.platform()
        state.branches[BASE] = platform_double.BASE_SHA
        platform_double.save(state, self.host_path)
        body["bar"] = {
            "account": "gh-app:%s" % platform_double.APP,
            "bases": [BASE], "refs": [],
            "accounts": {"owner": ["owner-account-1"], "agent": ["agent-bot"],
                         "governor": ["gh-app:%s" % platform_double.APP]},
            "settle": 5,
            "train": {"branch": BASE, "app": "svc-bvh-gov", "remote": "r",
                      "work": str(self.tmp / "train-work"),
                      "run_cmd": '"%s" -c pass'
                                 % sys.executable.replace("\\", "/"),
                      "land": False},
        }
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body

    # -- the bar's own state file: what an earlier tick wrote ---------------
    def seed(self, **bar):
        """The hook's state file, seeded with the facts an earlier tick saved.

        The facts about merges (`merged_from`, `merged_through`, `landed`) are
        kept under the digest of the repository and base they belong to
        (`bar/train.records_home`), so a fixture seeds them there -- the product's
        own answer for this train block, never a hand-spelled scope.
        """
        import train as train_module
        scopes = {}
        mine = {}
        for key in ("merged_from", "merged_through", "landed"):
            if key in bar:
                mine[key] = bar.pop(key)
        if mine:
            scopes[train_module.records_home(self.body["bar"]["train"])] = mine
            bar["scopes"] = scopes
        path = Path(self.roots.state) / "bar-drift.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"bar": bar, "drift": {}}, sort_keys=True),
                        encoding="utf-8")
        return path

    # -- the platform's own rows -------------------------------------------
    def host_state(self):
        return platform_double.load(self.host_path)

    def save_host(self, state):
        platform_double.save(state, self.host_path)

    def a_merged_row(self, state, head_ref="pr/1"):
        """One pull request merged into the base, at the platform's own head."""
        state.branches[head_ref] = HEAD
        state.commits[HEAD] = {"tree": "tree-head", "message": "a change",
                               "parents": [platform_double.BASE_SHA]}
        number = state.add_pr(head_ref, BASE, "a change outside the train", "")
        state.merge_now(number, merged_at=NEWS)
        return number

    # -- what the owner received -------------------------------------------
    def pages(self, code=None):
        """The page comments the far side holds, optionally for one code."""
        prefix = "bvh:page:bar:"
        rows = [row for row in self.tracker_tags()
                if str(row.get("key") or "").startswith(prefix)]
        if code is not None:
            rows = [row for row in rows
                    if str(row.get("key") or "").startswith(prefix + code + ":")]
        return rows

    def tracker_tags(self):
        """Every comment row the far side holds, read fresh from its file."""
        self.tracker.reload()
        return self.tracker.all_rows()

    def named_pages(self, note):
        """The page entries the tick's own report names, by call and code."""
        named = (note.get("report") or {}).get("named") or []
        return [one for one in named if isinstance(one, dict)
                and one.get("call") == "page"]


class Base(object):
    """The world, and what the owner received: one page, keyed, and no second."""

    def world(self):
        world = PagesWorld()
        self.addCleanup(world.close)
        return world

    def one_page(self, world, code, first, second):
        """The page arrived once, is keyed, and the second tick added none."""
        self.assertEqual(first["returncode"], 0, "the tick did not finish: %s"
                         % (first["stderr"][-1500:],))
        pages = world.pages(code)
        self.assertEqual(len(pages), 1,
                         "the owner was not told (%s): the pages are %r"
                         % (code, [one.get("key") for one in world.pages()]))
        self.assertTrue(str(pages[0].get("key") or "").startswith(
            "bvh:page:bar:%s:" % (code,)),
            "the page is keyed %r" % (pages[0].get("key"),))
        self.assertEqual(second["returncode"], 0, "the second tick did not "
                         "finish: %s" % (second["stderr"][-1500:],))
        after = world.pages(code)
        self.assertEqual([one.get("id") for one in after],
                         [one.get("id") for one in pages],
                         "the next tick wrote a second page: %r"
                         % ([one.get("id") for one in after],))


class Once(Base, unittest.TestCase):
    """One comment arrives; the next tick adds none."""

    def test_a_merge_outside_the_train_reaches_the_owner(self):
        world = self.world()
        state = world.host_state()
        world.a_merged_row(state)
        world.save_host(state)
        world.seed(merged_from={BASE: EARLY})
        first = world.tick_once()
        second = world.tick_once()
        self.one_page(world, "outside_train_merge", first, second)

    def test_a_merged_side_that_cannot_be_read_reaches_the_owner(self):
        world = self.world()
        state = world.host_state()
        number = world.a_merged_row(state)
        # the closed listing still names the pull request; the platform no
        # longer has it, so the read of the merged side fails on that row
        stale = dict(state.prs[number], number=999)
        del state.prs[number]
        state.prs[1000 + number] = stale
        world.save_host(state)
        world.seed(merged_from={BASE: EARLY})
        first = world.tick_once()
        second = world.tick_once()
        self.one_page(world, "adapter_unknown", first, second)

    def test_a_merge_at_a_head_the_bar_never_evaluated_reaches_the_owner(self):
        world = self.world()
        state = world.host_state()
        number = world.a_merged_row(state)
        world.save_host(state)
        world.seed(evaluated=[[int(number), OTHER]])
        first = world.tick_once()
        second = world.tick_once()
        self.one_page(world, "merged_head_differs", first, second)

    def test_a_withdrawal_the_host_does_not_show_gone_reaches_the_owner(self):
        world = self.world()
        world.seed(pending_revokes=[[1, OTHER, "approval_missing"]])
        first = world.tick_once()
        second = world.tick_once()
        self.one_page(world, "revoke_failed", first, second)


class Refused(Base, unittest.TestCase):
    """A page that is refused is named in the tick's report, with its code."""

    def test_a_refused_page_is_named_with_its_code(self):
        world = self.world()
        state = world.host_state()
        world.a_merged_row(state)
        world.save_host(state)
        world.seed(merged_from={BASE: EARLY})
        body = world.config_body()
        body["page_ticket"] = "NOSUCH-1"      # a ticket the tracker does not hold
        world.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                     encoding="utf-8")
        note = world.tick_once()
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.pages(), [],
                         "a page was delivered to a ticket nobody holds")
        named = world.named_pages(note)
        self.assertEqual(len(named), 1,
                         "the refused page is not named in the tick's report: %r"
                         % ((note.get("report") or {}).get("named"),))
        self.assertTrue(named[0].get("code"),
                        "the named page carries no code: %r" % (named[0],))
        self.assertIn("bvh:", str(named[0].get("key") or ""),
                      "the named page does not name its key: %r" % (named[0],))

    def test_a_tick_names_only_its_own_refused_pages(self):
        """A governor that loops must not repeat an old refusal every tick."""
        import bar_hook
        hook = bar_hook.Hook.__new__(bar_hook.Hook)
        hook.pages_refused = [{"call": "page", "code": "x", "key": "bvh:x"}]
        report = types.SimpleNamespace(named=[])
        hook._flush_pages({}, report)
        hook._flush_pages({}, report)
        self.assertEqual(len(report.named), 1,
                         "an old refusal was named again: %r" % (report.named,))


if __name__ == "__main__":
    unittest.main()
