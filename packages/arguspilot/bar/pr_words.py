#!/usr/bin/env python3
"""pr_words — one question about a pull request's state, answered for both hosts.

GitHub and Bitbucket do not say a pull request's state in the same words:

  * GitHub states `open`, `closed`, and `merged` (only in the `merged` field; a
    merged PR's `state` is `closed`);
  * Bitbucket Cloud states `OPEN`, `MERGED`, `DECLINED` and `SUPERSEDED`, and a
    declined or superseded PR is closed without a merge.

`bar/hosts.py` passes the host's own word through in `PrView.state` (it says
which platform answered, never a normalised fiction). Every reader that asks
"is it open?", "is it merged?" or "is it closed without a merge?" asks **here**,
so a word one host uses and another never says cannot decide a ticket's fate.
A word this module does not know is **neither**: not open, not merged, not
closed-without-merge, so a caller that must act on "closed" does not act, and
one that must act on "merged" does not.

Stdlib only, Python 3.10.
"""
INTERFACE = "PrWords"

#: The words a platform uses for a pull request that is still open.
OPEN = ("open", "opened")
#: The words a platform uses for a merged pull request. GitHub's `pr_state`
#: already answers `merged` for one; Bitbucket states `MERGED`.
MERGED = ("merged",)
#: Closed and never merged: GitHub's `closed`, Bitbucket's `declined` (a rejected
#: PR) and `superseded` (replaced by a newer one on the same branch).
CLOSED_UNMERGED = ("closed", "declined", "superseded")


def word(state):
    """The state as one lower-case word, or "" for anything that is not text."""
    return str(state or "").strip().lower()


def is_open(state):
    """Is the pull request still open?"""
    return word(state) in OPEN


def is_merged(state):
    """Was the pull request merged?"""
    return word(state) in MERGED


def closed_without_merge(state):
    """Was it closed and never merged? An unknown word is neither."""
    return word(state) in CLOSED_UNMERGED


def describe(state):
    """One sentence for a report, naming the word the host used."""
    return ("the pull request is %r" % (state,)) if state else \
        "the host states no state for the pull request"
