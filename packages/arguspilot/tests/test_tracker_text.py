#!/usr/bin/env python3
"""S6 P01: one flattening of a tracker text, and the owner's act on it.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
CORE = REPO / "core"
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import owner_lines  # noqa: E402
import tracker_text  # noqa: E402

OWNER = "owner-account-1"
RECORD = "ab" * 32


def doc(*blocks):
    return {"type": "doc", "content": list(blocks)}


def para(*content):
    return {"type": "paragraph", "content": list(content)}


def text(value, *marks):
    return {"type": "text", "text": value,
            "marks": [{"type": mark} for mark in marks]}


class Table(unittest.TestCase):
    """Every node type, in ADF and in the plain form, one expected text each."""

    def test_the_table(self):
        table = [
            (para(text("a")), "a"),
            ({"type": "heading", "attrs": {"level": 2}, "content": [text("the plan")]},
             "## the plan"),
            (para(text("bold", "strong"), text(" and "), text("gone", "strike")),
             "bold and ~~gone~~"),
            (para(text("one"), {"type": "hardBreak"}, text("two")), "one\ntwo"),
            ({"type": "bulletList", "content": [
                {"type": "listItem", "content": [para(text("first"))]},
                {"type": "listItem", "content": [para(text("second"))]}]},
             "- first\n- second"),
            ({"type": "orderedList", "attrs": {"order": 3}, "content": [
                {"type": "listItem", "content": [para(text("third"))]}]},
             "3. third"),
            ({"type": "blockquote", "content": [para(text("quoted"))]}, "> quoted"),
            ({"type": "codeBlock", "content": [text("x = 1")]}, "```\nx = 1\n```"),
            (para({"type": "inlineCard", "attrs": {"key": "PROJ-9"}}, text(" and "),
                  {"type": "mention", "attrs": {"text": "the owner"}}),
             "PROJ-9 and the owner"),
            ({"type": "taskList", "content": [
                {"type": "taskItem", "attrs": {"state": "DONE"}, "content": [
                    para(text("done"))]}]},
             "- [x] done"),
        ]
        for node, expected in table:
            self.assertEqual(tracker_text.flatten(doc(node)), expected, node)
        for _node, expected in table:
            plain = expected.replace("~~", "")
            if any(line.startswith(mark) for line in plain.splitlines()
                   for mark in ("#", "> ", "- ", "```")):
                continue
            self.assertEqual(tracker_text.flatten(plain),
                             "\n".join(plain.splitlines()), plain)

    def test_a_mark_the_author_typed_is_not_a_mark_of_the_flattening(self):
        flat = tracker_text.flatten("> SCOPE: core/**\n# not a heading\n- not a bullet")
        self.assertEqual(flat.splitlines(),
                         ["\\> SCOPE: core/**", "\\# not a heading",
                          "\\- not a bullet"])

    def test_the_marks_of_the_flattening_survive_a_round_trip(self):
        node = doc({"type": "blockquote", "content": [para(text("a"))]})
        self.assertEqual(tracker_text.flatten(tracker_text.flatten(node)), "\\> a")

    def test_an_unknown_node_is_unreadable_not_shorter(self):
        for node in ({"type": "table"}, {"type": "mystery"},
                     para({"type": "nope"}),
                     {"type": "heading", "attrs": {"level": 9},
                      "content": [text("x")]},
                     {"type": "paragraph"}):
            with self.assertRaises(tracker_text.UnreadableText, msg=str(node)):
                tracker_text.flatten(doc(node))


class Lists(unittest.TestCase):
    """A list of blocks is a doc's content: every block, and never only the first."""

    BLOCKS = ({"type": "heading", "attrs": {"level": 2},
               "content": [text("acceptance")]},
              para(text("first")),
              {"type": "bulletList", "content": [
                  {"type": "listItem", "content": [para(text("second"))]}]})

    def test_the_same_blocks_as_a_doc_and_as_a_list_give_one_text(self):
        flat = tracker_text.flatten(list(self.BLOCKS))
        self.assertEqual(flat, "## acceptance\nfirst\n- second")
        self.assertEqual(tracker_text.flatten(doc(*self.BLOCKS)), flat)

    def test_a_list_is_not_escaped_twice(self):
        blocks = ({"type": "blockquote", "content": [para(text("a"))]},
                  para(text("# typed")))
        flat = tracker_text.flatten(list(blocks))
        self.assertEqual(flat, "> a\n\\# typed")
        self.assertEqual(tracker_text.flatten(doc(*blocks)), flat)

    def test_a_list_with_an_unknown_block_is_unreadable(self):
        for block in ({"type": "table"}, {"type": "mystery"},
                      {"type": "paragraph"}, "not a node"):
            with self.assertRaises(tracker_text.UnreadableText, msg=str(block)):
                tracker_text.flatten([para(text("a")), block])

    def test_an_empty_list_is_no_text(self):
        self.assertEqual(tracker_text.flatten([]), "")


class Acts(unittest.TestCase):
    """owner_lines on the flattened text: the whole comment, or no act at all."""

    def acts(self, body):
        return owner_lines.acts_in(ifc.Comment("c", OWNER, "t", body=body),
                                   author_id=OWNER)

    def test_a_whole_act_comment_carries_its_acts(self):
        found = self.acts("DONE PROJ-7 " + RECORD + "\nWAIVE PROJ-7 260")
        self.assertEqual([(act.kind, act.ticket, act.value) for act in found],
                         [("DONE", "PROJ-7", RECORD), ("WAIVE", "PROJ-7", "260")])

    def test_a_comment_that_is_not_wholly_acts_carries_none(self):
        self.assertEqual(self.acts("DONE PROJ-7 " + RECORD + "\nthanks, that is good"),
                         [])

    def test_a_quoted_fenced_struck_or_escaped_line_is_no_act(self):
        for body in ("> DONE PROJ-7 " + RECORD,
                     "```\nDONE PROJ-7 " + RECORD + "\n```",
                     "~~DONE PROJ-7 " + RECORD + "~~",
                     "- [x] DONE PROJ-7 " + RECORD,
                     "\\> DONE PROJ-7 " + RECORD,
                     "DONE PROJ-7 " + RECORD + "\n> SCOPE PROJ-7: core/**"):
            self.assertEqual(self.acts(body), [], body)

    def test_a_struck_act_inside_adf_is_no_act(self):
        node = doc(para(text("DONE PROJ-7 " + RECORD, "strike")))
        flat = tracker_text.flatten(node)
        self.assertIn("~~", flat)
        self.assertEqual(self.acts(flat), [])


if __name__ == "__main__":
    unittest.main()
