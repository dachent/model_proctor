#!/usr/bin/env python3
"""host_api_table — the one table of the host calls this adapter makes.

The table is **made by a script** from the host's own API description
(`host-api.json`, served as `/openapi.json`, version 2.10.2 on this machine) and
reduced to the calls used here; it is committed beside this module as
`host_api_table.json`, so the adapter, the fake host and the tests read one
table instead of each carrying its own copy.

What the description states, the table takes from it: the method, the path, the
query parameters, the body's required and optional keys, and — where the served
document resolves them — the `data` keys of the answer. The served document
leaves several answers as `$ref`s with no `components` to resolve them; for
those the keys come from the S3 receipt (`lanes/s1/S3.md`, the session objects
it read back) and the row says so (`source: "receipt"`). **Every answer is
wrapped in `{code, msg, data, request_id}` and `code == 0` is success** — the
host answers 200 with `code` 40001/50001 for a refused call, so the code decides
and the status only where there is no code.

Regenerate:

    python packages/arguspilot/host_api_table.py <host-api.json> \
        packages/arguspilot/host_api_table.json

Python 3.10, standard library only.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TABLE = HERE / "host_api_table.json"
ENVELOPE = ("code", "msg", "data", "request_id")
OK_CODE = 0

#: call name -> (doc path, method). The one place a call's route is written.
ROUTES = {
    "meta": ("/api/v1/meta", "get"),
    "list": ("/api/v1/sessions", "get"),
    "create": ("/api/v1/sessions", "post"),
    "session": ("/api/v1/sessions/{session_id}", "get"),
    "rename": ("/api/v1/sessions/{session_id}/profile", "post"),
    "prompt": ("/api/v1/sessions/{session_id}/prompts/{prompt_id}", "put"),
    "abort": ("/api/v1/sessions/{session_id}/prompts/{tail}", "post"),
    "cancel": ("/api/v1/sessions/{session_id}:cancel", "post"),
    "prompts": ("/api/v1/sessions/{session_id}/prompts", "get"),
    "turns": ("/api/v1/sessions/{session_id}/agents/{agent_id}/turns", "get"),
}

#: The concrete path each call puts on the wire (the doc's route, resolved).
PATHS = {
    "meta": "/api/v1/meta",
    "list": "/api/v1/sessions",
    "create": "/api/v1/sessions",
    "session": "/api/v1/sessions/{session_id}",
    "rename": "/api/v1/sessions/{session_id}/profile",
    "prompt": "/api/v1/sessions/{session_id}/prompts/{prompt_id}",
    "abort": "/api/v1/sessions/{session_id}/prompts/{prompt_id}:abort",
    "cancel": "/api/v1/sessions/{session_id}:cancel",
    "prompts": "/api/v1/sessions/{session_id}/prompts",
    "turns": "/api/v1/sessions/{session_id}/agents/{agent_id}/turns",
}

#: Where the served document does not resolve an answer: the S3 receipt's keys.
#: `lanes/s1/S3.md` line 3 ("id, title, activity, busy, agent_id,
#: parent_session_id, metadata, agent_config, created_at, updated_at, archived,
#: workspace_id, pending_interaction") and its "last_turn_outcome" line.
RECEIPT_DATA = {
    "create": ["id", "title", "activity", "metadata", "agent_config",
               "workspace_id", "created_at"],
    "session": ["id", "title", "activity", "last_turn_outcome", "busy",
                "metadata", "agent_config", "parent_session_id", "created_at"],
    "list": ["items"],
    "rename": ["id", "title"],
}
RECEIPT_REQUIRED = {
    "create": ["id", "title"],
    "session": ["id", "title", "activity"],
    "list": ["items"],
    "rename": ["id", "title"],
}

#: The query each call sends (the receipt's forms, S3.md lines 3 and 6).
QUERY = {
    "list": {"has_prompt": "boolean", "busy": "boolean",
             "page_size": "integer"},
    "turns": {"page_size": "integer"},
}


def _schema(entry, status="200"):
    response = (entry.get("responses") or {}).get(status) or {}
    return (((response.get("content") or {}).get("application/json") or {})
            .get("schema") or {})


def _props(schema):
    """The properties of a schema, one level through `anyOf`/`$ref` when they
    can be resolved; `None` when the document does not state them."""
    if not isinstance(schema, dict):
        return None
    if schema.get("properties"):
        return schema["properties"]
    for alt in (schema.get("anyOf") or schema.get("oneOf") or []):
        if alt.get("type") == "object" and alt.get("properties"):
            return alt["properties"]
    return None


def _data_keys(schema):
    """The `data` keys the document states, or None."""
    props = _props(schema)
    if not props:
        return None
    whole = _props(props.get("code") and schema or schema)
    envelope = props if "code" in props else (whole or {})
    data = (envelope or {}).get("data")
    if not isinstance(data, dict):
        return None
    found = _props(data)
    if found:
        return sorted(found)
    return None


def build(doc):
    info = doc.get("info") or {}
    calls = {}
    for name, (path, method) in ROUTES.items():
        node = (doc.get("paths") or {}).get(path, {}).get(method)
        if node is None:
            raise SystemExit(f"the document has no {method.upper()} {path}")
        body = (node.get("requestBody") or {})
        schema = (((body.get("content") or {}).get("application/json") or {})
                  .get("schema") or {})
        data_keys = _data_keys(_schema(node))
        source = "document" if data_keys else "receipt"
        if data_keys is None:
            data_keys = RECEIPT_DATA.get(name)
        row = {
            "method": method.upper(),
            "path": PATHS[name],
            "route": path,
            "body_required": sorted(schema.get("required") or []),
            "body_keys": sorted((schema.get("properties") or {})),
            "query": QUERY.get(name, {}),
            "answer": {"envelope": list(ENVELOPE), "ok_code": OK_CODE,
                       "data": data_keys,
                       "data_required": RECEIPT_REQUIRED.get(name)
                       if source == "receipt" else None,
                       "source": source},
        }
        calls[name] = row
    return {
        "schema": "bvh.host_api_table/1",
        "api": {"title": info.get("title"), "version": info.get("version"),
                "envelope": list(ENVELOPE), "ok_code": OK_CODE,
                "description": (info.get("description") or "")[:200]},
        "calls": calls,
    }


def write(source, target):
    doc = json.loads(Path(source).read_text(encoding="utf-8"))
    table = build(doc)
    Path(target).write_text(json.dumps(table, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")
    return table


def load(path=None):
    """The committed table, checked for shape before anyone uses it."""
    path = Path(path) if path else TABLE
    table = json.loads(path.read_text(encoding="utf-8"))
    if table.get("schema") != "bvh.host_api_table/1":
        raise ValueError("not a host api table")
    api = table.get("api") or {}
    if not api.get("version") or api.get("ok_code") != 0:
        raise ValueError("the host api table carries no version or ok code")
    for name in ROUTES:
        row = (table.get("calls") or {}).get(name)
        if not row or not row.get("method") or not row.get("path"):
            raise ValueError(f"the host api table has no call {name!r}")
        if row["answer"]["envelope"] != list(ENVELOPE):
            raise ValueError(f"{name}: the envelope is not the host's")
    return table


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-3])
        return 2
    table = write(argv[0], argv[1])
    print(json.dumps({"api": table["api"]["version"],
                      "calls": sorted(table["calls"])}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
