#!/usr/bin/env python3
"""py_start — the one start of a python child the governor makes (STO-1[4]).

`-B` stops an interpreter *writing* bytecode; it does not stop it **reading** a
`__pycache__` entry planted beside a module whose header matches the source
(magic, mtime, size). So every python process the governor starts — the tick by
its definition, the train's script, the dead-man command, the worker delegate,
the council round, the roster, a probe — is started here:
`-X pycache_prefix=<root>/.pycache-never-read -B`, a folder nothing writes (with
`-B` nothing is written there), so every import below it compiles from its
source.

A lane's own child is **not** the governor and is started as its project says:
`run_lease`'s child, `lane_order`'s verify and revision commands and a
`{python}` in a trusted command are the lane's, under the lane's credential, and
they are not routed here (the list is `NOT_GOVERNOR` in
`core/tests/test_py_start.py`).

The start is also **checked**, not only built: `main()` of the tick and of the
dead-man calls `check()`, and a process started without a prefix is refused by
name when a release manifest is present (a release somewhere has a definition
that would have passed it) and named in the report — `no_bytecode_prefix` —
when the tree is a development one.

Stdlib only, Python 3.10.
"""
import os
from pathlib import Path

#: The folder the interpreter is told to read bytecode from: nothing writes it.
NO_BYTECODE = ".pycache-never-read"
#: The state a start with no prefix reports in a development tree.
NO_PREFIX_STATE = "no_bytecode_prefix"


def tree_root(script):
    """The tree a script belongs to: the folder whose child is `core`/`packages`."""
    path = Path(script).resolve()
    for parent in path.parents:
        if (parent / "core").is_dir() or (parent / "packages").is_dir():
            return parent
    return path.parent


def prefix(script, root=None):
    """The bytecode prefix this start names: <root>/.pycache-never-read."""
    root = Path(root) if root is not None else tree_root(script)
    return root / NO_BYTECODE


def flags(script=None, root=None, extra_flags=()):
    """The interpreter flags of one governor child: the prefix, `-B`, extras."""
    root = Path(root) if root is not None else tree_root(script)
    return (["-X", "pycache_prefix=%s" % (root / NO_BYTECODE), "-B"]
            + [str(one) for one in extra_flags])


def start(python, script, args=(), root=None, extra_flags=()):
    """The argv of one governor child: prefix, `-B`, then the script and args."""
    return ([str(python)] + flags(script, root, extra_flags)
            + [str(script)] + [str(one) for one in args])


def empty(prefix):
    """Is the bytecode cache prefix absent or empty? An unreadable one is no."""
    path = Path(str(prefix))
    try:
        if not path.exists():
            return True
        if not path.is_dir():
            return False
        return not any(path.iterdir())
    except OSError:
        return False


def has_prefix(argv):
    """(True, the prefix) when this argv names the bytecode prefix and `-B`."""
    values = [str(one) for one in (argv or ())]
    named = [one for one in values if one.startswith("pycache_prefix=")]
    return (len(named) == 1 and "-B" in values, named[0].split("=", 1)[1]
            if named else None)


def writing_on(flags=None):
    """Is bytecode writing on for this process?"""
    import sys
    flags = sys.flags if flags is None else flags
    return not (getattr(flags, "dont_write_bytecode", False)
                or getattr(sys, "dont_write_bytecode", False))


def check(manifest=None, environ=None, flags=None):
    """(state, code, detail) for the start of *this* process — the one rule.

    The tick's environment and the dead-man's start ask the same three questions
    here, so the two cannot disagree:

      * **a prefix with bytecode writing on** is refused (`refused`): the cache
        would be written outside the lock (STO-1 R22);
      * **a prefix whose folder holds files** is refused (`refused`): a bytecode
        cache planted there would be read like one planted beside a source
        (STO-1[4]);
      * **no prefix at all** with a release manifest present is `unstarted` — a
        *start* is refused by name (the release ships a definition that would
        have passed one) while an in-process governor names it and runs;
      * no prefix in a development tree is `no_bytecode_prefix`, named in the
        report with its why, and the run goes on.
    """
    import sys
    environ = dict(os.environ if environ is None else environ)
    flags = sys.flags if flags is None else flags
    named = getattr(sys, "pycache_prefix", None) or \
        environ.get("PYTHONPYCACHEPREFIX")
    writing = not (getattr(flags, "dont_write_bytecode", False)
                   or environ.get("PYTHONDONTWRITEBYTECODE") not in
                   (None, "", "0"))
    if named and writing:
        return ("refused", "policy_refused",
                "a bytecode cache prefix is in force with bytecode writing on: "
                "the cache would be written outside the lock (STO-1 R22)")
    if named and not empty(named):
        return ("refused", "policy_refused",
                "the bytecode cache prefix %s holds files: bytecode planted "
                "there would be loaded (STO-1 [4])" % (named,))
    if named:
        return "ok", None, ""
    present = isinstance(manifest, str) and bool(manifest.strip()) \
        and os.path.isfile(manifest)
    if present:
        return ("unstarted", "policy_refused",
                "the governor was started without a bytecode prefix while the "
                "release manifest %s is present: start it by its definition "
                "(STO-1[4]: -X pycache_prefix=<release>/%s -B)"
                % (manifest, NO_BYTECODE))
    return (NO_PREFIX_STATE, None,
            "this tree ships no release manifest and the process was started "
            "without a bytecode prefix: imports here may come from a planted "
            "__pycache__ entry (STO-1[4] asks for %s)" % NO_BYTECODE)
