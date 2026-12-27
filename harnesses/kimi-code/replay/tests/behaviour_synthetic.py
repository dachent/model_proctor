"""A synthetic archive for the behaviour-corpus tests (S-FX).

Small enough to read, shaped like the host's records (a user prompt, tool calls
and results, a queue operation, a stop-hook summary), and dated in the future so a
fixture built here can never be mistaken for a recorded incident.
"""
import json
from pathlib import Path

LINKS = {
    "session-alpha": {"root": "old", "path": "session-alpha.jsonl", "family": "claude"},
}

RECORDS = [
    {"type": "user", "timestamp": "2030-01-01T00:00:00.000Z",
     "message": {"role": "user", "content": "run the check"}},
    {"type": "assistant", "timestamp": "2030-01-01T00:00:01.000Z",
     "message": {"role": "assistant", "content": [
         {"type": "tool_use", "name": "Read", "input": {"file_path": "alpha.txt"}}]}},
    {"type": "user", "timestamp": "2030-01-01T00:00:02.000Z",
     "message": {"role": "user", "content": [
         {"type": "tool_result", "is_error": True,
          "content": "File content (90000 tokens) exceeds maximum allowed tokens."}]}},
    {"type": "assistant", "timestamp": "2030-01-01T00:00:03.000Z",
     "message": {"role": "assistant", "content": [
         {"type": "tool_use", "name": "Read", "input": {"file_path": "alpha.txt"}}]}},
    {"type": "user", "timestamp": "2030-01-01T00:00:04.000Z",
     "message": {"role": "user", "content": [
         {"type": "tool_result", "is_error": True,
          "content": "File content (90000 tokens) exceeds maximum allowed tokens."}]}},
    {"type": "assistant", "timestamp": "2030-01-01T00:00:05.000Z",
     "message": {"role": "assistant", "content": [
         {"type": "text", "text": "The check passes."}]}},
    {"type": "system", "subtype": "stop_hook_summary", "timestamp": "2030-01-01T00:00:06.000Z",
     "preventedContinuation": False, "hasOutput": False, "hookCount": 2},
]

SPEC = {
    "case_id": "synthetic-retry-identical-read",
    "event_shape": "GOV3-retry-unclassified",
    "file": "session-alpha",
    "before": 2,
    "after": 1,
    "seed": "synthetic",
    "anchor": {"kind": "verdict", "verdict": "RETRY_NOT_CLASSIFIED", "occurrence": 1},
    "expect": {"verdict": "RETRY_NOT_CLASSIFIED"},
    "source_note": "synthetic seed: an identical read repeated after a deterministic "
                   "too-large failure",
}


def write_archive(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / LINKS["session-alpha"]["path"]
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in RECORDS:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    id_map = root / "id-map.json"
    id_map.write_text(json.dumps(LINKS, indent=2, sort_keys=True) + "\n",
                      encoding="utf-8", newline="\n")
    return root, id_map
