"""tracker_text: one flattening of a tracker text, for bodies and comments.

A ticket's description and its comments come in two forms, plain text and ADF, and
both are flattened here -- in one place, with one set of rules, and losing no
meaning:

    heading          `#`, `##`, ... by level
    bullet list      `- ` per item
    numbered list    `1. `, `2. `, ...
    block quote      `> ` per line
    code block       fenced with triple backticks
    struck text      ~~the text~~, on the line, never split
    bold, italic     dropped; the line is not split and no marker is added
    hard break       a new line
    issue link, card, mention   its key or its text, inside the line
    unknown node     the whole text is `unreadable` (a refusal), never shorter

Two rules keep the marks honest when an author types them himself: a **plain**
line that would begin with one of the marks this module writes is escaped with a
backslash (`\\> SCOPE: ...`), so a quoted, fenced or struck line can never be
mistaken for a plain one -- and `owner_lines` reads the escaped form as text.

Where this differs from the port: `jira_plan.body_of` / `text_of` join the `text`
nodes with a plain line break and drop every node they do not know, so headings,
quotes, fenced code and struck text arrive flattened to prose and an unknown node
arrives as nothing. This module writes the marks, keeps the marks of the author
distinguishable from its own, and refuses an unknown node.

Stdlib only, Python 3.10.
"""
MARKS = ("#", "> ", "- ", "```", "~~")

#: Node types that are structure only: their content is flattened in place.
_CONTAINERS = ("doc", "paragraph", "panel", "blockquote", "listItem", "mediaSingle",
               "mediaGroup", "taskList", "taskItem", "heading", "expand", "nestedExpand")
#: Marks that change nothing in the text: the words stay, the emphasis goes.
_DROPPED_MARKS = ("strong", "em", "underline", "strike", "code", "textColor",
                  "backgroundColor", "link", "subsup")


class UnreadableText(RuntimeError):
    """The text holds a node this module cannot flatten without losing meaning."""

    def __init__(self, node_type):
        self.node_type = str(node_type)
        super().__init__("unreadable: %s" % self.node_type)


def _escape(line):
    """A plain line that would begin with one of our marks is marked as plain."""
    for mark in MARKS:
        if line.startswith(mark):
            return "\\" + line
    return line


def _marks_are_known(marks):
    for mark in marks or ():
        if not isinstance(mark, dict):
            raise UnreadableText("mark")
        if mark.get("type") not in _DROPPED_MARKS and mark.get("type") != "strike":
            raise UnreadableText(mark.get("type"))
        if mark.get("type") == "strike":
            raise UnreadableText("strike-mark-on-node")


def _inline(nodes, out):
    """Flatten inline nodes into `out`, one string per node."""
    for node in nodes or ():
        out.append(_flatten_inline(node))


def _flatten_inline(node):
    if not isinstance(node, dict):
        raise UnreadableText(type(node).__name__)
    kind = node.get("type")
    marks = [mark.get("type") for mark in node.get("marks") or ()
             if isinstance(mark, dict)]
    if kind == "text":
        text = node.get("text")
        if not isinstance(text, str):
            raise UnreadableText("text-without-text")
        if "strike" in marks:
            return "~~%s~~" % text
        for mark in marks:
            if mark not in _DROPPED_MARKS:
                raise UnreadableText(mark)
        return text
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention",):
        attrs = node.get("attrs") or {}
        value = attrs.get("text") or attrs.get("displayName") or attrs.get("id")
        if not isinstance(value, str) or not value:
            raise UnreadableText("mention-without-text")
        return value
    if kind in ("emoji",):
        attrs = node.get("attrs") or {}
        value = attrs.get("text") or attrs.get("shortName")
        if not isinstance(value, str) or not value:
            raise UnreadableText("emoji-without-text")
        return value
    if kind in ("inlineCard", "card", "issue", "issueLink"):
        attrs = node.get("attrs") or {}
        value = attrs.get("key") or attrs.get("url") or attrs.get("text")
        if not isinstance(value, str) or not value:
            raise UnreadableText(kind + "-without-a-key")
        return value
    raise UnreadableText(kind)


def _flatten_block(node, out):
    if not isinstance(node, dict):
        raise UnreadableText(type(node).__name__)
    kind = node.get("type")
    content = node.get("content")
    if kind == "doc":
        for child in content or ():
            _flatten_block(child, out)
        return
    if kind == "paragraph":
        if content is None:
            raise UnreadableText("paragraph-without-content")
        parts = []
        _inline(content, parts)
        text = "".join(parts)
        for line in text.split("\n"):
            out.append(_escape(line))
        return
    if kind == "heading":
        attrs = node.get("attrs") or {}
        level = attrs.get("level", 1)
        if not isinstance(level, int) or level < 1 or level > 6:
            raise UnreadableText("heading-level")
        parts = []
        _inline(content, parts)
        out.append("#" * level + " " + "".join(parts))
        return
    if kind == "blockquote":
        inner = []
        for child in content or ():
            _flatten_block(child, inner)
        for line in inner:
            out.append("> " + line)
        return
    if kind in ("bulletList", "orderedList"):
        attrs = node.get("attrs") or {}
        start = attrs.get("order", 1)
        number = start if isinstance(start, int) else 1
        for child in content or ():
            inner = []
            _flatten_block(child, inner)
            marker = "- " if kind == "bulletList" else "%d. " % number
            for index, line in enumerate(inner):
                out.append(marker + line if index == 0 else "  " + line)
            number += 1
        return
    if kind == "listItem":
        for child in content or ():
            _flatten_block(child, out)
        return
    if kind == "codeBlock":
        parts = []
        _inline(content, parts)
        out.append("```")
        for line in "".join(parts).split("\n"):
            out.append(line)
        out.append("```")
        return
    if kind == "rule":
        out.append("---")
        return
    if kind in ("mediaSingle", "mediaGroup"):
        out.append("[media]")
        return
    if kind == "taskList":
        for child in content or ():
            _flatten_block(child, out)
        return
    if kind == "taskItem":
        attrs = node.get("attrs") or {}
        state = attrs.get("state")
        inner = []
        for child in content or ():
            _flatten_block(child, out=inner)
        mark = "- [%s] " % ("x" if state == "DONE" else " ")
        for index, line in enumerate(inner):
            out.append(mark + line if index == 0 else "  " + line)
        return
    if kind in ("panel", "expand", "nestedExpand"):
        for child in content or ():
            _flatten_block(child, out)
        return
    raise UnreadableText(kind)


def flatten(value):
    """The text of an ADF document or a plain string, with its marks, or a refusal."""
    if value is None:
        return ""
    if isinstance(value, str):
        return "\n".join(_escape(line) for line in value.splitlines())
    if isinstance(value, list):
        # a list is a doc's content: every block, each flattened as the doc
        # flattens it (so nothing is escaped twice), and one unknown block makes
        # the whole text unreadable -- text that gets shorter in silence is never
        # an answer
        out = []
        for child in value:
            _flatten_block(child, out)
        return "\n".join(out)
    if not isinstance(value, dict):
        raise UnreadableText(type(value).__name__)
    if "type" not in value:
        raise UnreadableText("object-without-type")
    out = []
    if value.get("type") == "doc":
        _flatten_block(value, out)
    elif value.get("type") in ("paragraph", "heading", "codeBlock", "blockquote",
                               "bulletList", "orderedList"):
        _flatten_block(value, out)
    else:
        raise UnreadableText(value.get("type"))
    return "\n".join(out)
