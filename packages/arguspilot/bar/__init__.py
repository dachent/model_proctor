"""The governor's merge bar (S5): the read, the verdict, the approval, the drift.

One evaluator decides, from what it READ of the host at one head, whether a pull
request may carry the governor's approval or its check. It writes nothing except
through `approval.py`, it reads no council row and imports no council module
(COU-4), and it never merges into `main` (MRG-5).

Modules, in the order of the step plan:
  refusal    the closed reason vocabulary: one code per refusal
  inventory  the required-job manifest, read from the base branch
  evidence   one read of a head: runs, jobs, approvals, rule, trees
  hosts      the Bitbucket and GitHub CodeHost transports
  bar_evaluator  the one verdict
  approval   approve, re-read, revoke; one approval per head
  admission  a PR into `main` gets a check only with the sprint's A/B verdict
  drift      MRG-4: settings read, page once, budget, revoke on expiry
  manifest   MRG-2: the pre-push manifest and the cheap checks
  suite      the refusal-test suite as a case set
  cli        the shipped entry point

`bar.decide(host, number, stores)` is the one shipped entry the governor, the CLI
and the suite all drive: it reads every input and then asks `evaluator.evaluate`,
which refuses an input it was not given.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from decision import Decision, Stores, decide, from_host  # noqa: E402,F401

