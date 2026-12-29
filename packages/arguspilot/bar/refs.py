"""One reading of a ref: `main`, `refs/heads/main` and `origin/main` are one name.

Every place the bar compares a ref — the merge policy, the admission's base — goes
through `normalise`, so two spellings of one branch cannot pass for two branches
and an unknown spelling is refused rather than guessed at.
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
#: The prefixes a remote-tracking or fully qualified spelling carries.
PREFIXES = ("refs/remotes/origin/", "refs/heads/", "refs/remotes/",
            "origin/", "remotes/origin/")
FORBIDDEN = ("refs/tags/", "refs/pull/", "refs/merge-requests/", "HEAD",
             "@", "^", "~", ":")


def normalise(ref, call="normalise"):
    """The branch name a spelling names; an unreadable spelling refuses."""
    if not isinstance(ref, str) or not ref.strip():
        raise refusal.BarRefused(call, ifc.ARGUMENT_MISSING, "no ref")
    text = ref.strip()
    for bad in FORBIDDEN:
        if text == bad or text.startswith(bad) or bad in text:
            raise refusal.BarRefused(
                call, "ref_unknown",
                "%r is not a branch name: %r names something a branch is not"
                % (text, bad))
    for prefix in PREFIXES:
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


def is_main(ref, call="is_main"):
    return normalise(ref, call) == "main"
