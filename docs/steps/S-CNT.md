# S-CNT: the test count read from the source

`scripts/count_tests.py` answers the number `python -m unittest discover`
reports, without importing or running anything. It exists so the merge train
can re-derive `docs/baseline` from the merged tree with a script of the **base**
commit, never one of the PR.

## The forms it understands

A closed list; everything else that can touch a test class or a test name is
refused with file and line (`count_undecidable`).

1. Module level: class statements, imports, functions, plain assignments,
   resolved in order (the later binding wins, as `dir(module)` shows it);
   `A = B`; `from <helper> import *` of a module of this tree; `del`.
2. A class or import under a module-level `if`/`try`/`for`/`while`/`with`: a
   constant condition is followed; otherwise the branches must agree on which
   names are case classes, or it is refused. `if __name__ == "__main__":` is
   skipped.
3. A class body: `def`, `async def`, assignments, the docstring, nested
   classes. `test_x = <constant>` hides an inherited method; `del test_x`
   removes a name bound in that body. Any other statement in a class that is or
   can be a base of a case is refused. Methods resolve by C3 MRO.
4. Method decorators: unittest's `skip`/`skipIf`/`skipUnless`/`expectedFailure`,
   `mock.patch`, `staticmethod`/`classmethod`; class decorators: only unittest's
   skip family. Anything else is refused.
5. Outside a function: `setattr`, `delattr`, `type(a, b, c)`, `globals()`,
   `locals()`, `vars()`, `exec`, `eval`, an attribute assignment or `del`, and
   an assignment into a class or through a call, are refused.
6. A base is a builtin or standard-library name (no case), a class of this tree
   (read, also outside the suite, by the suite's import path), or the class is
   refused — and only a class that could be counted.
7. `raise SkipTest` at module level, `load_tests`, a syntax error and a bad
   encoding are refused. Files are read as `utf-8-sig`.

## The rule for core/merge_train.py

One command form, no `--check` first: the train regenerates the baseline from
the merged tree and stops the PR when the script refuses.

- command: `["python", "<T>/scripts/count_tests.py", "--write", "--root", "."]`,
  where `<T>` is the base commit's tree (the script is the base's, never the
  PR's) and the working directory `D` holds the declared inputs.
- inputs: `D`'s `test*.py` and helper `.py` of every suite the baseline names,
  plus `D/docs/baseline/baseline.json` and `D/docs/baseline/TEST_BASELINE.md`.
- outputs: a rewrite of those two files with the same key order, row order and
  `skipped`/`failed`, and only `ran` changed (a lower `ran` refuses without
  `--allow-lower`); exit 0. A refusal (`count_undecidable`, `suite_unlisted`,
  `suite_missing`, `count_lower_refused`) exits 1 and the train stops this PR.

## Checks it carries

`scripts/tests/test_count_tests.py` holds a table of 26 review cases plus 12 of
this lane's own (a diamond, a name bound twice, an import of an import, a class
shadowed by a function, a helper outside the suite): each row must give the
loader's number or refuse, never a third answer. The registry entry
`docs/controls/registry/scripts__count_tests.json` proves the refusal with a
drifted baseline and a clean twin.
