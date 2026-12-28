"""One reading of a base ref: the names the project declares, letter for letter.

Every place the bar compares a base — the merge policy, the admission's base —
goes through `declared`, so two spellings of one branch cannot pass for two
branches and an unknown spelling is refused rather than guessed at.

The closed set (r34): a base may carry **one** known prefix — `refs/heads/`,
`refs/remotes/<a declared remote>/` or `<a declared remote>/` — and what remains
must be **exactly** one of the names the project declares (`main` and the sprint
branches), letter for letter. Anything else is `ref_unknown`: a base the bar
cannot name is refused, never read as "not main" (a `MAIN`-bound admission PR
would otherwise pass as a step PR).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Refs"
#: The one prefix for a branch's own name.
HEADS = "refs/heads/"
#: The remotes every build this runs against declares; a caller may add its own
#: (`refs/remotes/<remote>/` and `<remote>/` are then stripped once each).
REMOTES = ("origin",)
FORBIDDEN = ("refs/tags/", "refs/pull/", "refs/merge-requests/", "HEAD",
             "@", "^", "~", ":")


def prefixes(remotes=()):
    """The prefixed spellings a base may carry, one of which may be removed."""
    out = [HEADS]
    for remote in tuple(dict.fromkeys(tuple(REMOTES) + tuple(remotes or ()))):
        if not isinstance(remote, str) or not remote.strip():
            continue
        name = remote.strip()
        out.append("refs/remotes/%s/" % name)
        out.append("%s/" % name)
    return tuple(out)


def _bare(ref, remotes, call):
    """The name after exactly one known prefix, or a refusal."""
    if not isinstance(ref, str) or not ref.strip():
        raise refusal.BarRefused(call, ifc.ARGUMENT_MISSING, "no ref")
    text = ref.strip()
    for bad in FORBIDDEN:
        if text == bad or text.startswith(bad) or bad in text:
            raise refusal.BarRefused(
                call, "ref_unknown",
                "%r is not a branch name: %r names something a branch is not"
                % (text, bad))
    for prefix in prefixes(remotes):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if not text or "/" == text or text.startswith("/") or text.endswith("/"):
        raise refusal.BarRefused(call, "ref_unknown",
                                 "%r is not a branch name" % (ref,))
    if text.startswith("-") or ".." in text or " " in text or "\\" in text:
        raise refusal.BarRefused(call, "ref_unknown",
                                 "%r is not a branch name" % (ref,))
    return text


def normalise(ref, call="normalise"):
    """The branch name a spelling names; an unreadable spelling refuses."""
    return _bare(ref, (), call)


def declared(ref, *, names, remotes=(), call="declared"):
    """The declared name this base spells, or `ref_unknown`.

    `names` is the project's own list (`main` and its sprint branches). One known
    prefix may be removed; the rest must be one of the names, letter for letter
    -- `MAIN` is not `main`, and `refs/remotes/upstream/main` is no spelling of
    it unless `upstream` is a declared remote. Anything else refuses here, so no
    caller can read it as "not main" and judge the PR as a step PR.

    `names`, `remotes` and `call` are keyword-only (r36): a third positional
    argument once passed the *call* name where the remotes belong, which declared
    a remote literally called `bar_hook`. `remotes` is a list of remote names; a
    bare string is refused, never read as a run of one-letter remotes.
    """
    names = _word_list("names", names, call)
    remotes = _word_list("remotes", remotes, call)
    name = _bare(ref, remotes, call)
    if name not in names:
        raise refusal.BarRefused(
            call, "ref_unknown",
            "%r names no base the project declares (%s): one of %s may be "
            "removed once, and the rest must be one of them letter for letter"
            % (ref, ", ".join(names) or "nothing",
               ", ".join(prefixes(remotes))))
    return name


def _word_list(name, value, call):
    """A list of names; a bare string is refused, never split into letters."""
    if value is None:
        return ()
    if isinstance(value, str):
        raise refusal.BarRefused(
            call, ifc.ARGUMENT_MISSING,
            "%s is a list of names, not the string %r" % (name, value))
    out = []
    for one in value:
        if not isinstance(one, str) or not one.strip():
            raise refusal.BarRefused(
                call, ifc.ARGUMENT_MISSING,
                "%s holds a name that is not text: %r" % (name, one))
        out.append(one.strip())
    return tuple(dict.fromkeys(out))
