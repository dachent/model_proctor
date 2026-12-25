"""One path comparison for tests that see two spellings of one file.

CI hands a test `%TEMP%` in the 8.3 form (`C:\\Users\\RUNNER~1\\...`) while a
launcher resolves the paths it prints (`C:\\Users\\runneradmin\\...`). They are
one file; `os.path.realpath` gives the long form for both, and `normcase` makes
the drive letter and the case agree.

A test compares paths through `same_path`, never by string equality.
"""
import os


def resolved(value):
    """A path's long, absolute, case-folded spelling, as far as it exists."""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(value))))


def same_path(left, right):
    """True when two spellings name one path (8.3 form included)."""
    return resolved(left) == resolved(right)
