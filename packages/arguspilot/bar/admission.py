"""A PR into `main` gets the governor's check only with the sprint's A/B verdict.

The verdict is read through S10-C's entry point (`packages/arguspilot/ab_verdict.py`,
`gate()` over the joined record: one judge, no second one). What must hold:

  * a verdict exists for the sprint and stands on this tree; the tree it names is
    the tree the admission is judged on, and the head and the merge result are
    compared with it (MRG-3's tree test, used alike to give and to revoke);
  * the verdict is a pass (`PASS` or `NO OUTPUT CHANGE`): a FAIL, a
    NOT_MEASURED or an INCOMPLETE gives the check nothing, and a waiver covers an
    item of a verdict, never its absence (AB-1);
  * the source is the registered sprint branch, and the head is the one the
    verdict was issued for;
  * the rest of the bar's checks are the step PR's, run on the same read — a PR
    into `main` is not an easier PR.

`merge()` refuses `main` for every caller: the harness never merges into `main`,
you do (MRG-5).
"""
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
_PKG = os.path.dirname(_HERE)
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import refs  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Admission"

#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-5-admission-needs-verdict",)
MAIN = "main"
PASSING = ("PASS", "NO OUTPUT CHANGE")


class Judged(NamedTuple):
    """The verdict as the caller read it from S10-C's entry point, and its tree.

    The gate is one judge and it runs where the record is (`ab_verdict.gate`,
    `from_record` below); a caller that already holds its answer hands it here in
    this shape, so nothing judges twice.
    """

    verdict: str = ""
    tested_tree: str = ""
    tested_head: str = ""
    reasons: tuple = ()


class Admission(NamedTuple):
    """The admission's own answer, and the bar's verdict it was made on."""

    approved: bool
    reasons: tuple = ()
    bar: object = None
    verdict: str = ""
    tested_tree: str = ""
    tested_head: str = ""
    sprint: str = ""
    read: object = None

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"approved": self.approved,
                "reasons": [one.as_dict() for one in self.reasons],
                "verdict": self.verdict, "sprint": self.sprint,
                "tested_tree": self.tested_tree, "tested_head": self.tested_head,
                "bar": None if self.bar is None else self.bar.as_dict()}


def _facts(record):
    facts = record.get("facts") if isinstance(record, dict) else None
    return facts if isinstance(facts, dict) else {}


def verdict_of(record, waivers=None, call="verdict_of"):
    """S10-C's one judge: (verdict, tested tree, tested head, why it did not pass)."""
    reasons = []
    if isinstance(record, Judged):
        return record.verdict, record.tested_tree, record.tested_head, list(
            record.reasons)
    if record is None:
        return "", "", "", [refusal.make("verdict_missing", MAIN,
                                         "no A/B record for the sprint")]
    if not isinstance(record, dict):
        return "", "", "", [refusal.make("verdict_missing", MAIN,
                                         "the record is a %s, not an object"
                                         % type(record).__name__)]
    import ab_verdict
    try:
        gate = ab_verdict.gate(record, waivers)
    except ab_verdict.Refused as exc:
        return "", "", "", [refusal.make("verdict_missing", MAIN,
                                         "the record was refused: %s"
                                         % exc.code)]
    facts = _facts(record)
    tested = str(facts.get("head_tree_sha") or "")
    head = str(facts.get("head_sha") or "")
    verdict = str(getattr(gate.result, "verdict", "") or "")
    if not tested:
        reasons.append(refusal.make("verdict_missing", MAIN,
                                    "the verdict names no tree"))
    if verdict not in PASSING:
        reasons.append(refusal.make("verdict_failed", MAIN,
                                    "the verdict is %r" % (verdict,)))
    return verdict, tested, head, reasons


def judged(verdict, tested_tree, tested_head=""):
    """The shape a caller hands over: the gate's answer, its tree and its head."""
    reasons = []
    if not tested_tree:
        reasons.append(refusal.make("verdict_missing", MAIN,
                                    "the verdict names no tree"))
    if verdict not in PASSING:
        reasons.append(refusal.make("verdict_failed", MAIN,
                                    "the verdict is %r" % (verdict,)))
    return Judged(str(verdict or ""), str(tested_tree or ""), str(tested_head or ""),
                  tuple(reasons))


def check(read, record, cfg=None, *, waivers=None):
    """The admission PR's verdict: the A/B first, then the step PR's own checks."""
    cfg = dict(cfg or {})
    if isinstance(record, Judged):
        verdict, tested, head = record.verdict, record.tested_tree, record.tested_head
        reasons = list(record.reasons)
    else:
        verdict, tested, head, reasons = verdict_of(record, waivers)
    log = refusal.ReasonLog()
    log.extend(reasons)
    if read is None or getattr(read, "pr", None) is None:
        log.add("adapter_unknown", MAIN, "no read to decide from")
        return Admission(False, tuple(log.reasons), verdict=verdict,
                         tested_tree=tested, tested_head=head,
                         sprint=str(cfg.get("sprint") or ""), read=read)
    pr = read.pr
    # MRG-5 (reviewer's rows 4 and r34): the base is compared with the names the
    # project declares -- here `main` -- after removing ONE known prefix
    # (`refs/heads/`, `refs/remotes/<declared remote>/`, `<declared remote>/`).
    # Anything else, other letter case included, is an unknown base: refused by
    # name, never "not main" (which would let it pass as a step PR).
    try:
        into_main = refs.declared(pr.base_ref, names=(MAIN,),
                              call="admission") == MAIN
    except Exception as exc:                       # noqa: BLE001 - named
        log.add("ref_unknown", pr.base_ref,
                "the base cannot be read as a declared name (%s): %s"
                % (getattr(exc, "code", None) or type(exc).__name__,
                   getattr(exc, "detail", "") or ""))
        into_main = False
    if not into_main:
        log.add("verdict_missing", pr.base_ref,
                "an admission PR's base is %r, not %r" % (pr.base_ref, MAIN))
    registered = cfg.get("registered_branch")
    if registered and pr.head_ref != registered:
        log.add("source_not_registered", pr.head_ref,
                "the registered sprint branch is %r" % (registered,))
    if head and pr.head_sha and pr.head_sha != head:
        log.add("verdict_stale", pr.head_sha[:12],
                "the verdict was issued for %s" % head[:12])
    bar_cfg = dict(cfg)
    bar_cfg.pop("registered_branch", None)
    bar_cfg["expect_contains"] = True
    bar_cfg["tested_tree"] = tested or None
    bar_cfg["tested_head"] = head or None
    bar = evaluator.evaluate(read, bar_cfg)
    for one in bar.reasons:
        log.add(one.code, one.subject, one.detail)
    approved = not log.reasons
    return Admission(approved, tuple(log.reasons), bar, verdict, tested, head,
                     str(cfg.get("sprint") or ""), read)


def merge(host, number, *, expected_head, expected_base, message, intent_key):
    """Never `main`: the harness's own merge is refused here, before the host."""
    raise refusal.BarRefused(
        "merge", ifc.ADAPTER_REFUSED,
        "the harness never merges into %r: an admission is merged by the owner "
        "(MRG-5)" % MAIN)


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ['check'] + ARGV
    sys.exit(cli.main(ARGV))
