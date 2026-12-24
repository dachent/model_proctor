#!/usr/bin/env python3
"""host_api_table — the one table of the host calls this adapter makes.

The table is **made by a script** from the host's own API description
(`host-api.json`, served as `/openapi.json`, version 2.10.2 on this machine) and
reduced to the calls used here; it is committed beside this module as
`host_api_table.json`. The adapter and the fake host both read it: the fake
checks every request and every answer against the schemas in it.

**`$ref`s are resolved** under the description's top-level `schemas` key (97 of
them), inlined to a bounded depth, so the table carries the answer and body
schemas themselves and not only a list of keys.

**Where S3 measured something else, S3 wins and the difference stands in the
table by name.** Each such row is a `differences` line of the call, quoted from
`lanes/s1/S3.md`; a call with none says nothing and means "the description".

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
MAX_DEPTH = 8

#: call name -> (doc route, method). The one place a call's route is written.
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

#: The concrete path each call puts on the wire.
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

#: Where the receipt measured the host doing something the description does not
#: say (or not doing what it makes required). Each line names the source.
DIFFERENCES = {
    "list": [
        "the description marks include_archive, exclude_empty and archived_only "
        "as required list queries; S3 line 3 read 200 without them, so the "
        "adapter sends neither and the fake does not require them",
        "S3 line 3: the listing pages at 100 (has_more, next_page_token), and a "
        "session appears under has_prompt=false before its first prompt and "
        "under has_prompt=true after it, so the adapter reads both",
    ],
    "session": [
        "the description's Session has no busy, agent_config or parent_session_id "
        "(S3's short_session read them, line 3), so the adapter reads the state "
        "from activity and the model is not read back from the session",
    ],
    "prompt": [
        "the description has 40927 (ErrorPromptIdConflict) for a prompt id "
        "already in use; the adapter reads it as 'landed', never as a refusal",
    ],
    "abort": [
        "S3 line 11: a queued prompt aborts with {\"aborted\": true} at "
        "POST .../prompts/{prompt_id}:abort; a prompt that has started answers "
        "aborted: false",
    ],
    "cancel": [
        "S3 line 24: an idle session answers {\"cancelled\": false}, and cancel "
        "is per session (a parent's cancel does not reach its children)",
    ],
}


def _resolve(node, doc, depth=0, seen=()):
    """Inline every `$ref` under the description's top-level `schemas`."""
    if depth > MAX_DEPTH or not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = str(node["$ref"]).rsplit("/", 1)[-1]
        if name in seen:
            return {"type": "object", "cycle": name}
        target = (doc.get("schemas") or {}).get(name)
        if target is None:
            return {"type": None, "unresolved": node["$ref"]}
        return _resolve(target, doc, depth + 1, seen + (name,))
    out = {}
    for key, value in node.items():
        if key == "properties":
            out[key] = {name: _resolve(inner, doc, depth + 1, seen)
                        for name, inner in value.items()}
        elif key in ("items", "additionalProperties", "not"):
            out[key] = _resolve(value, doc, depth + 1, seen)
        elif key in ("anyOf", "oneOf", "allOf"):
            out[key] = [_resolve(inner, doc, depth + 1, seen) for inner in value]
        else:
            out[key] = value
    return out


def _schema(entry, status="200"):
    response = (entry.get("responses") or {}).get(status) or {}
    return (((response.get("content") or {}).get("application/json") or {})
            .get("schema") or {})


def _branches(schema):
    """The `oneOf` alternatives of a response, one level down."""
    if not isinstance(schema, dict):
        return []
    for key in ("oneOf", "anyOf"):
        if isinstance(schema.get(key), list):
            return schema[key]
    return [schema]


def _answer(node, doc):
    """The success envelope and the refusal codes the call can answer with."""
    ok = None
    refusals = []
    for branch in _branches(node):
        resolved = _resolve(branch, doc)
        props = resolved.get("properties") or {}
        code = props.get("code") or {}
        enum = code.get("enum") or []
        if enum == [OK_CODE]:
            ok = resolved
        elif enum:
            for one in enum:
                refusals.append(one)
    if ok is None:
        raise SystemExit("the description's answer has no code 0 branch")
    return {"ok": ok, "refusals": sorted(set(refusals))}


def build(doc):
    info = doc.get("info") or {}
    calls = {}
    for name, (route, method) in ROUTES.items():
        node = (doc.get("paths") or {}).get(route, {}).get(method)
        if node is None:
            raise SystemExit(f"the document has no {method.upper()} {route}")
        params = node.get("parameters") or []
        query = {}
        for one in params:
            if one.get("in") == "query":
                query[one.get("name")] = {
                    "type": (one.get("schema") or {}).get("type"),
                    "required": bool(one.get("required")),
                }
        body = (node.get("requestBody") or {})
        body_schema = _resolve((((body.get("content") or {})
                                 .get("application/json") or {})
                                .get("schema") or {}), doc)
        answer = _answer(_schema(node), doc)
        calls[name] = {
            "method": method.upper(),
            "path": PATHS[name],
            "route": route,
            "query": query,
            "body": body_schema,
            "answer": {"envelope": list(ENVELOPE), "ok_code": OK_CODE,
                       "ok": answer["ok"], "refusals": answer["refusals"]},
            "differences": DIFFERENCES.get(name, []),
        }
    return {
        "schema": "bvh.host_api_table/2",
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
    if table.get("schema") != "bvh.host_api_table/2":
        raise ValueError("not a host api table (v2)")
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
        print("usage: host_api_table.py <host-api.json> <out.json>")
        return 2
    table = write(argv[0], argv[1])
    print(json.dumps({"api": table["api"]["version"],
                      "calls": sorted(table["calls"]),
                      "differences": {name: len(row["differences"])
                                      for name, row in table["calls"].items()
                                      if row["differences"]}},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
