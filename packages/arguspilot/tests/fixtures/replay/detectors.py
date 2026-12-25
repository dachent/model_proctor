"""Test detectors: one that works, one that never fires, one that breaks.

A detector answers the window it is handed. Each of these reads the row's own
`case` field, so it names the family's verdict and no other.
"""

VERDICT_OF = {"R1": "UNADMITTED_SPAWN", "R3": "VIOLATION",
              "R4": "IDLE_WITH_READY_WORK", "R12": "UNADMITTED_SPAWN"}


def fires(window):
    """Names the family's verdict at the first row of the fixture."""
    events = window.get("events") or []
    for event in events:
        case = event.get("case") or ""
        if case.endswith("-calm"):        # a clean twin is meant to stay quiet
            return {"verdict": None, "evidence": {}}
        family = case.split("-", 1)[0]
        if family in VERDICT_OF:
            return {"verdict": VERDICT_OF[family], "evidence": {}}
        return {"verdict": None, "evidence": {}}
    return {"verdict": None, "evidence": {}}


def never(window):
    """A detector that says nothing, whatever it is shown."""
    return {"verdict": None, "evidence": {}}


def ends_on_import():
    """A module that ends the process while it is being loaded."""
    raise SystemExit(0)


def ends(window):
    """A detector that ends the whole process, which must not end the run."""
    events = window.get("events") or []
    if events and (events[0].get("case") or "").startswith("R4"):
        raise SystemExit(0)
    return {"verdict": None, "evidence": {}}


def breaks(window):
    """A detector that raises for R3, so the producer's run aborts mid-way."""
    events = window.get("events") or []
    if events and events[0].get("case") == "R3":
        raise RuntimeError("this detector broke on purpose")
    return {"verdict": None, "evidence": {}}
