"""Verify a board snapshot against the derived selected set.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/verify_board.py (verbatim; the port record is added only)

Thin wrapper (PROJ-758 spine bootstrap, owner directive 2026-11-10): the
sprint set authority is `selected_set.py` -- the tickets whose live Jira
status is "Selected for Development", resolved into selected_set.json. This
module keeps the historical CLI shape `python verify_board.py <snapshot>` and
its PASS/FAIL exit codes (0/1); spine.json and the PROJ-758 comment are
provenance only and are never read for the key list.
"""
import collections
import json
import sys
from pathlib import Path

import selected_set
from selected_set import SelectedSetError


def main(snapshot: Path) -> int:
    try:
        result = selected_set.verify_board(snapshot)
    except SelectedSetError as exc:
        print(f"refusal: {exc}", file=sys.stderr)
        return 1
    # Presentation only: status counts for the human-readable report. The
    # parse below is defensive: selected_set.verify_board already refused any
    # unreadable/unparseable snapshot above, so a failure here is converted
    # to the same controlled refusal shape (refusal line + exit 1), never a
    # traceback.
    try:
        rows = json.loads(Path(snapshot).read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        print(f"refusal: unreadable_snapshot: {snapshot} is not UTF-8: {exc}",
              file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"refusal: unreadable_snapshot: cannot read {snapshot}: {exc}",
              file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"refusal: unparseable_snapshot: {snapshot} is not JSON: {exc}",
              file=sys.stderr)
        return 1
    if isinstance(rows, dict):
        rows = rows.get("issues") or rows.get("values") or []
    status = {r["key"]: r["fields"]["status"]["name"] for r in rows}
    print("non-Done count:", len(rows))
    print("status counts:", dict(collections.Counter(status.values())))
    print("SELECTED keys with wrong status:", result["wrong_status"])
    print("NON-SELECTED keys not Backlog:", result["non_selected_not_backlog"])
    print("extra Selected outside set:", result["extra_selected"])
    print("RESULT:", "PASS" if result["ok"] else "FAIL")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python verify_board.py <snapshot>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1])))
