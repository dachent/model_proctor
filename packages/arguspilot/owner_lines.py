"""owner_lines: the owner's word is a line, not a mood.

One reader for the acts an owner writes into a tracker comment, and nothing else
is an act:

    DONE <KEY> <record hash>
    SCOPE <KEY>: <path>[, <path>]
    GO <KEY>
    WAIVE <KEY> <member>
    LAND <KEY>: <condition>
    WITHDRAW SCOPE <KEY>
    CLOSE <incident id>
    RESOLVE <conflict> <relay>
    DECIDE <grant> active|revoked
    MET <ruling>: <evidence>
    GRANT MERGE #<n> <head sha> UNTIL <time with zone>
    WITHDRAW GRANT MERGE #<n>

A line is read only when it is a whole line of the closed form, outside quotes,
fenced code and list items: `> SCOPE: ...`, `- [x] GO ...` and a line inside a
fence are text, however they read. Every act line carries its own id -- the
comment id and its line number -- so two acts in one comment never share one
row, and an act's own line is the one that counts. A comment's author is an
**account id** -- a display name is never compared, because a person chooses
their own.
`record_grant`'s source rules in `core/grant_register.py` decide what an approval
source is; this module decides what an approval *says*.

A `DONE` line carries the closure record's hash, so one line serves one close: the
caller passes the hash it issued, and a line with another hash (or none) is not
that close's act. `SCOPE` acts are per ticket and the **newest** one rules whole;
older ones are history, never an addition. A scope line's paths may be globs; the
glob engine is still `core/decisions.py`.

Stdlib only, Python 3.10.
"""
import re

import tracker_text

ACT_KINDS = ("DONE", "SCOPE", "GO", "WAIVE", "LAND", "WITHDRAW",
             "CLOSE", "DIRECTIVE", "RESOLVE", "DECIDE", "MET", "GRANT",
             "WITHDRAW_GRANT")
#: A ticket key as the tracker writes it; the ledger's row is the authority for
#: whether the key exists, and this is the shape a line may name.
KEY_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")
HASH_PATTERN = re.compile(r"[0-9a-f]{8,64}")
#: One whole token: a conflict, a grant, a ruling or a relay id. The caller
#: compares it with the register's own id whole, never as a substring.
TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]*"

_FENCE = re.compile(r"^[ \t]*(```|~~~)")
_QUOTED = re.compile(r"^[ \t>]+")
_LIST_OR_CODE = re.compile(r"^[ \t]*(?:[-*+][ \t]+(?:\[[ xX]\][ \t]+)?|\d+[.)][ \t]+|`|#)")
_STRUCK = re.compile(r"~~")
_ESCAPED = re.compile(r"^\\")
_ACT = {
    "DONE": re.compile(r"^DONE[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])"
                       r"[ \t]+(?P<value>[0-9a-f]{8,64})$"),
    "SCOPE": re.compile(r"^SCOPE(?:[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-]))?"
                        r"[ \t]*:[ \t]*(?P<value>\S.*)$"),
    "GO": re.compile(r"^GO[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])$"),
    "WAIVE": re.compile(r"^WAIVE[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])"
                        r"[ \t]+(?P<value>\S+)$"),
    "LAND": re.compile(r"^LAND[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])"
                       r"[ \t]*:[ \t]*(?P<value>\S.*)$"),
    "WITHDRAW": re.compile(r"^WITHDRAW[ \t]+SCOPE[ \t]+"
                           r"(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])$"),
    # AUT-3#1: the owner's directive for a ticket: its words follow the colon
    # and are the directive's text, written back before the ticket is started.
    "DIRECTIVE": re.compile(r"^DIRECTIVE[ \t]+(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])"
                            r"[ \t]*:[ \t]*(?P<value>\S.*)$"),
    # STO-4/AUT-8: the owner's answer to one incident's page. The id is the
    # store's own (`INC-<stamp>-<hex>`), and nothing else here is an incident.
    "CLOSE": re.compile(r"^CLOSE[ \t]+(?P<key>INC-[0-9A-Za-z]+"
                        r"(?:-[0-9A-Za-z]+)*)$"),
    # AUT-2 R23/J-1: the owner's word on one relay conflict names the conflict
    # and the relay that holds; the operator's request only points at the comment
    "RESOLVE": re.compile(r"^RESOLVE[ \t]+(?P<key>RC-%s)[ \t]+"
                          r"(?P<value>relay-%s)$" % (TOKEN, TOKEN)),
    # AUT-2/AUT-7: the grant's state and the condition's evidence stand in the
    # owner's line; the command's arguments only point at it
    "DECIDE": re.compile(r"^DECIDE[ \t]+(?P<key>%s)[ \t]+"
                         r"(?P<value>active|revoked)$" % (TOKEN,)),
    "MET": re.compile(r"^MET[ \t]+(?P<key>%s)[ \t]*:[ \t]*(?P<value>\S.*)$"
                      % (TOKEN,)),
    # AUT-1#2 / MRG-4: one merge exception, typed where its pull request lives.
    # The head is the full sha and the time carries its zone; both are held to
    # their rules in `owner_channel._apply` (the head must be the PR's own now,
    # the time not past and not further away than a grant's own limit).
    "GRANT": re.compile(r"^GRANT[ \t]+MERGE[ \t]+#(?P<key>[1-9][0-9]*)[ \t]+"
                        r"(?P<value>[0-9a-f]{40}(?:[ \t]+UNTIL[ \t]+\S.*)?)$"),
    "WITHDRAW_GRANT": re.compile(r"^WITHDRAW[ \t]+GRANT[ \t]+MERGE[ \t]+"
                                 r"#(?P<key>[1-9][0-9]*)$"),
}


class Line:
    """One owner act: its kind, the row it names, its value and where it came from.

    `line` is the act's own id inside the comment (its 1-based line number):
    two acts of one comment stand apart, and a row an act writes is named after
    the act's line, never after the comment alone.
    """

    __slots__ = ("kind", "ticket", "value", "comment_id", "at", "line")

    def __init__(self, kind, ticket, value, comment_id, at, line=0):
        self.kind = kind
        self.ticket = ticket
        self.value = value
        self.comment_id = comment_id
        self.at = at
        self.line = int(line or 0)

    def as_dict(self):
        return {"kind": self.kind, "ticket": self.ticket, "value": self.value,
                "comment_id": self.comment_id, "at": self.at,
                "line": self.line}

    def __eq__(self, other):
        return isinstance(other, Line) and self.as_dict() == other.as_dict()

    def __repr__(self):
        return "Line(%r, %r, %r, line=%r)" % (self.kind, self.ticket,
                                              self.value, self.line)


def _outside_numbered(body):
    """(line number, line) for the lines that may carry an act.

    None of them is quoted, fenced, struck or marked: a line the author wrote
    with a mark himself arrives escaped from `tracker_text.flatten`
    (`\\> SCOPE: ...`), so it is text here as well.
    """
    out = []
    in_fence = False
    for number, line in enumerate((body or "").splitlines(), 1):
        if _FENCE.match(line):
            in_fence = not in_fence
            return []
        if in_fence:
            return []
        if _QUOTED.match(line) or _LIST_OR_CODE.match(line) or _ESCAPED.match(line) \
                or _STRUCK.search(line):
            return []
        out.append((number, line.rstrip()))
    return out


def _outside(body):
    """The lines that may carry an act: none of them is quoted, fenced, struck or marked."""
    return [line for _number, line in _outside_numbered(body)]


def acts_in(comment, *, author_id=None):
    """The acts one comment carries, and only if **every** line of it is an act.

    `comment` is an `interfaces.Comment` whose body is already flattened by
    `tracker_text.flatten`. `author_id` is the owner's account id when the caller
    has one: a comment of another author carries no act, a comment with no author
    id carries none, and a comment holding one line that is not an act carries
    none either -- the owner's word is not a mood to be found among prose.
    """
    if author_id is not None:
        if not isinstance(comment.author_id, str) or \
                comment.author_id != author_id:
            return []
    elif not isinstance(comment.author_id, str) or not comment.author_id.strip():
        return []
    body = getattr(comment, "body", None)
    try:
        body = tracker_text.flatten(body)
    except tracker_text.UnreadableText:
        return []
    lines = [(number, line) for number, line in _outside_numbered(body)
             if line.strip()]
    if not lines:
        return []
    found = []
    for number, line in lines:
        for kind in ACT_KINDS:
            match = _ACT[kind].match(line.strip())
            if not match:
                continue
            value = match.groupdict().get("value")
            key = match.group("key") or getattr(comment, "key", None)
            if kind in ("SCOPE", "WITHDRAW") and not key:
                return []
            found.append(Line(kind, key, value, comment.comment_id,
                              getattr(comment, "at", ""), line=number))
            break
        else:
            return []
    return found


def _act_lines(text):
    """(line number, line) for the lines an act reader may read."""
    out = []
    in_fence = False
    for number, line in enumerate((text or "").splitlines(), 1):
        if re.match(r"^[ 	]*(```|~~~)", line):
            in_fence = not in_fence
            continue
        if in_fence or re.match(r"^[ 	>]+", line)                 or re.match(r"^[ 	]*(?:[-*+][ 	]+|\d+[.)][ 	]+|`|#)", line)                 or "~~" in line:
            continue
        out.append((number, line))
    return out


def acts_in_text(text, *, whole=True):
    """The acts of a bare text, as if the owner had written it (a ticket's own body).

    `whole` reads the act lines a prose text carries (a ticket's plan, where a
    GO line stands among its sentences); `whole=True` is the owner-comment rule,
    where one prose line means no act at all. Every act carries its line number.
    """
    bare = type("Bare", (), {"author_id": "text", "body": text,
                             "comment_id": "text", "at": "",
                             "key": None})()
    if whole:
        return acts_in(bare, author_id="text")
    found = []
    for number, line in _act_lines(text):
        for kind in ACT_KINDS:
            match = _ACT[kind].match(line.strip())
            if not match:
                continue
            found.append(Line(kind, match.group("key"),
                              match.groupdict().get("value"),
                              "text", "", line=number))
            break
    return found


def go_keys_in_text(text):
    """The keys a whole `GO <KEY>` act line names."""
    return [act.ticket for act in acts_in_text(text, whole=False) if act.kind == "GO"]


_GO_WORD = re.compile(r"\bgo\b[^\n]{0,12}(?<![A-Za-z0-9_-])(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])"
                      r"|(?<![A-Za-z0-9_-])(?P<key2>[A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9_-])[^\n]{0,12}\bgo\b",
                      re.IGNORECASE)
#: The honest forms of the word, in the same sentence as a key: no go at all.
_GO_HONEST = re.compile(r"\bgo(?:ing|[- ]?(?:live|on|through|to))\b", re.IGNORECASE)
_DO_NOT_START = re.compile(r"\b(?:do not|don't|must not|never)\s+start\s+"
                           r"([A-Za-z][A-Za-z0-9_]*-\d+)", re.IGNORECASE)


def go_mentions_in_text(text):
    """Every step id a line calls a go in some other shape, and never a whole act."""
    whole = {act.ticket for act in acts_in_text(text, whole=False) if act.kind == "GO"}
    found = []
    for line in (text or "").splitlines():
        if _GO_HONEST.search(line):
            line = _GO_HONEST.sub("", line)
        for match in _GO_WORD.finditer(line):
            token = match.group("key") or match.group("key2")
            if token and token not in whole and token not in found:
                found.append(token)
    return found


def holds_in_text(text):
    """The step ids the owner holds with "do not start"."""
    return sorted({match.group(1) for match in
                   _DO_NOT_START.finditer(text or "")})


_SCOPE_WORD = re.compile(r"\b(?:withdraw|scope)\b", re.IGNORECASE)


def scope_noise_in_text(text):
    """Lines that talk about withdraw or scope and are no act of the closed form."""
    acts = {(act.kind, line.strip()) for line, act in _line_acts(text)}
    count = 0
    for line in _outside(text):
        if not _SCOPE_WORD.search(line):
            continue
        if any(kind in ("SCOPE", "WITHDRAW") and text_line == line.strip()
               for (kind, text_line) in acts):
            continue
        count += 1
    return count


def _line_acts(text):
    """(line, act) for every line of `text` that is an act, in order."""
    out = []
    acts = acts_in_text(text)
    lines = [line.strip() for line in _outside(text) if line.strip()]
    for line, act in zip(lines, acts):
        out.append((line, act))
    return out


def acts_of(comments, *, author_id):
    """Every act of a ticket's comments by that one account, oldest comment first."""
    found = []
    for comment in comments or ():
        found.extend(acts_in(comment, author_id=author_id))
    return found


def newest(acts, kind, ticket):
    """The newest act of one kind for one ticket, or None; the ticket matches whole.

    Two acts of one comment share its time and id, so the later line is the
    newer act -- the last scope line of a comment counts.
    """
    if kind not in ACT_KINDS:
        raise ValueError("%r is not an owner act" % (kind,))
    matches = [act for act in acts if act.kind == kind and act.ticket == ticket]
    if not matches:
        return None
    return max(matches, key=lambda act: (str(act.at or ""),
                                        str(act.comment_id), act.line))


def scope_paths(value):
    """The paths a SCOPE act names: commas or newlines, each trimmed, none empty."""
    if not isinstance(value, str):
        return []
    out = []
    for part in re.split(r"[,]", value):
        part = part.strip().strip("`").strip()
        if part:
            out.append(part)
    return out


def grant_merge(value):
    """(head, stamp) of a GRANT MERGE line's value, or (None, None).

    The value is the full 40-hex head and `UNTIL <stamp>`: a line that names a
    head and no time (or extra words) is not this act as written, and the caller
    refuses it by name rather than reading part of it.
    """
    parts = str(value or "").split()
    if len(parts) != 3 or parts[1] != "UNTIL":
        return None, None
    return parts[0], parts[2]


def done_for(acts, ticket, record_hash):
    """The DONE act that closes this ticket with this record hash, or None."""
    want = (record_hash or "").strip().lower()
    for act in acts:
        if act.kind != "DONE" or act.ticket != ticket:
            continue
        if want and (act.value or "").lower() != want:
            continue
        if not want:
            return None
        return act
    return None
