"""The corpus the producer's tests use: four families, three rows each.

Made up like the shipped corpus, only shorter. Each row names its family in a
`case` field so the test detectors can route a verdict to it.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAMPS = {"R1": 1795302000000, "R3": 1795311500000,
          "R4": 1795301600000, "R12": 1795310200000}
VERDICT_OF = {"R1": "UNADMITTED_SPAWN", "R3": "VIOLATION",
              "R4": "IDLE_WITH_READY_WORK", "R12": "UNADMITTED_SPAWN"}
TYPES = {"R1": ["agent.text", "turn.prompt", "task.started"],
         "R3": ["task.started", "agent.text", "agent.text"],
         "R4": ["agent.text", "agent.text", "agent.text"],
         "R12": ["task.started", "task.started", "agent.text"]}


def rows(family, case=None):
    stamp = STAMPS[family]
    case = case or family
    lines = [{"_meta": "a made-up unit fixture of family " + family, "events": 3}]
    for index, at in enumerate((stamp - 2000, stamp - 1000, stamp + 1000)):
        lines.append({"offset": 100 * (index + 1), "time_ms": at,
                      "type": TYPES[family][index], "agentId": "home",
                      "case": case, "text": "a made-up row"})
    return lines


def write(root, expectations=None, skip=(), twins=True):
    """A corpus of the four families under `root`; `skip` leaves one out."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for family in STAMPS:
        if family in skip:
            continue
        (root / (family + "-unit.jsonl")).write_text(
            "\n".join(json.dumps(line) for line in rows(family)) + "\n",
            encoding="utf-8")
        if twins:
            (root / (family + "-calm.jsonl")).write_text(
                "\n".join(json.dumps(line) for line in
                           rows(family, family + "-calm")) + "\n",
                encoding="utf-8")
    if expectations is not None:
        document = expectations if isinstance(expectations, str) else json.dumps(
            expectations)
        (root / "expectations.json").write_text(document, encoding="utf-8")
    return root


def expectations(without=(), twins=True):
    """The sidecar: each family's verdict, and a quiet twin beside it."""
    out = {family: {"verdict": VERDICT_OF[family],
                    "must_precede_time_ms": STAMPS[family]}
           for family in STAMPS if family not in without}
    if twins:
        for family in STAMPS:
            out[family + "-calm"] = {"verdict": None}
    return out
