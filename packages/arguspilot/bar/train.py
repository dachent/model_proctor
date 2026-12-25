"""The governor's call into the merge train, and the two rules S5 adds to it.

The train is `core/merge_train.MergeTrain` (S2's code, unchanged): order,
composition, the derived-file rule, the eject-and-recompose, the no-stale-head
rule. This module does not re-implement any of that — it hands the train the
queue and the base and reads its report. What S5 owns here:

  * the regeneration command runs in an agent lane, never inside the governor:
    a batch that would regenerate while this process is the governor is refused
    (`regenerated_in_governor`), and the test makes such a run fail;
  * a PR merged outside the train (the host's own merge right, where it cannot
    be restricted) is missing from the batch record: it is named
    (`outside_train_merge`) and paged, not silently accepted.

The rest of the plan's train sentences are the train's own tests
(`core/tests/test_merge_train.py`, MRG-3); S5 passes the queue through and says
so in its report rather than repeating them.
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
import merge_train as merge_train_module  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Train"
#: The environment the governor sets for its own process; a lane does not have it.
GOVERNOR_ENV = "BVH_GOVERNOR_PID"


def in_governor(environ=None, pid=None):
    """Is this process the governor's own?"""
    environ = os.environ if environ is None else environ
    marker = str(environ.get(GOVERNOR_ENV) or "").strip()
    if not marker:
        return False
    return marker == str(os.getpid() if pid is None else pid)


def guard_regeneration(environ=None, derived=False):
    """Why a batch may not regenerate here, or `None` when it may."""
    if not derived:
        return None
    if in_governor(environ):
        return refusal.make(
            "regenerated_in_governor", "this process",
            "the derived-file command runs in an agent lane, never inside the "
            "governor")
    return None


def run(train, queue, *, environ=None, derived=False, page=None):
    """Run the train once; the report is the train's own, plus what S5 refuses."""
    stop = guard_regeneration(environ, derived)
    if stop is not None:
        if page is not None:
            page(stop)
        return {"base_ref": getattr(train, "base_ref", ""), "batches": [],
                "landed": [], "ejected": [], "pages": [stop.as_dict()],
                "refused": stop.text(), "runs": 0, "pushes": [],
                "idle": [], "recovered": [], "records": []}
    if callable(queue):
        reader = queue
    else:
        entries = queue_of(queue)
        reader = lambda: entries
    try:
        report = train.run(reader)
    except merge_train_module.TrainRefused as exc:
        return {"base_ref": getattr(train, "base_ref", ""), "batches": [],
                "landed": [], "ejected": [], "pages": [],
                "refused": str(exc), "runs": 0, "pushes": [], "idle": [],
                "recovered": [], "records": []}
    return report


def outside_train(report, open_prs, *, page=None):
    """Merged but not in the batch record: named, and paged where a page is given."""
    landed = set()
    for batch in (report or {}).get("batches") or ():
        for one in batch.get("landed") or ():
            landed.add(int(one) if str(one).isdigit() else one)
    for one in (report or {}).get("landed") or ():
        landed.add(int(one) if str(one).isdigit() else one)
    reasons = []
    for pr in open_prs or ():
        number = int(getattr(pr, "number", 0) or 0)
        if not number or getattr(pr, "state", "") != "merged":
            continue
        if number in landed:
            continue
        reason = refusal.make("outside_train_merge", number,
                              "merged and missing from the batch record")
        reasons.append(reason)
        if page is not None:
            page(reason)
    return tuple(reasons)


def train_for(host, runner, repo, base_ref, **kwargs):
    """The train over the adapters the governor holds: S2's class, not a copy."""
    return merge_train_module.MergeTrain(host, runner, repo, base_ref, **kwargs)


def queue_of(entries):
    """The queue the train reads: documents in, `QueueEntry` out, order kept."""
    out = []
    for one in entries or ():
        if isinstance(one, merge_train_module.QueueEntry):
            out.append(one)
        elif isinstance(one, dict):
            out.append(merge_train_module.QueueEntry(**one))
        else:
            raise refusal.BarRefused("queue_of", ifc.REQUEST_INVALID,
                                     "a queue entry is not an entry or a mapping")
    return tuple(out)
