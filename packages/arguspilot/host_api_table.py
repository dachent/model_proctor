#!/usr/bin/env python3
"""host_api_table — the one table of the host calls this adapter makes.

The table is **made by a script** from the host's own API description
(`host-api.json`, served as `/openapi.json`, version 2.11.0 on this machine) and
reduced to the calls used here; it is committed beside this module as
`host_api_table.json`. The adapter and the fake host both read it: the fake
checks every request and every answer against the schemas in it.

**`$ref`s are resolved** under the description's schemas — the top-level
`schemas` key 2.10.2 served, or `components.schemas` as 2.11.0 serves it (178
there) — inlined to a bounded depth, so the table carries the answer and body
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

#: The host facts, measured on the real host (2026-12-24) and kept as sentences
#: so a table test holds the fake against every one of them.
HOST_FACTS = (
    "no query: code 0, 50 items, total, has_more true, next_page_token present",
    "page=0 is code 40001; page=1 is the first page",
    "page=1 and page=2 give different items and no next_page_token (page mode)",
    "page=9999 is code 0, empty, has_more false",
    "without page, next_page_token is given while there is more (token mode)",
    "page_size=0 and page_size=5000 are code 40001; page_size=3 is fine",
    "sort=junk, busy=junk, has_prompt=junk are code 40001",
    "an unknown parameter name is ignored, code 0",
    "busy and has_prompt are optional",
    "archived=false is the default and hides the archived ones; archived=true is "
    "only the archived ones",
    "an unknown prompt id answers 40402 for an abort",
)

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
        "POST .../prompts/{prompt_id}:abort. 2.10.1: a prompt that has started "
        "answers aborted: false (S3). 2.11.0: the same case answers "
        "{\"aborted\": true} and its turn reads interrupted within 3 s, and an "
        "id that already ended answers 40402 (S-LOCK)",
    ],
    "cancel": [
        "S3 line 24: an idle session answers {\"cancelled\": false}, and cancel "
        "is per session (a parent's cancel does not reach its children)",
    ],
}


#: Every schema word this table may carry. A schema with a word outside this set
#: is refused by `check`, so the validator never silently ignores a rule.
KNOWN_WORDS = frozenset((
    "type", "enum", "required", "properties", "additionalProperties", "items",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength",
    "maxLength", "pattern", "format", "anyOf", "oneOf", "allOf", "nullable",
    "minItems", "maxItems", "uniqueItems", "default", "description", "title",
    "cycle", "unresolved", "example", "deprecated", "readOnly", "writeOnly",
    "$ref", "$schema", "definitions", "const",
))
KNOWN_FORMATS = frozenset(("date-time", "date", "uuid", "uri", "email",
                           "int64", "double", "binary", "byte", "password"))


class UnknownWord(ValueError):
    """The schema carries a word this validator does not know."""


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check(schema, value, where="value", out=None):
    """Every way `value` does not fit `schema`; [] means it fits.

    One validator for requests and answers, in the adapter and in the fake: it
    knows the words in `KNOWN_WORDS` and **refuses a schema word it does not
    know** (`UnknownWord`), so a rule can never be silently skipped.
    """
    out = out if out is not None else []
    if not isinstance(schema, dict):
        return out
    unknown = sorted(set(schema) - KNOWN_WORDS)
    if unknown:
        raise UnknownWord(f"{where}: the schema uses {unknown}")
    for alt_key in ("anyOf", "oneOf"):
        if isinstance(schema.get(alt_key), list):
            best = None
            for alt in schema[alt_key]:
                found = check(alt, value, where, [])
                if not found:
                    return out
                best = found if best is None else best
            out.extend(best or [f"{where}: no alternative fits"])
            return out
    if isinstance(schema.get("allOf"), list):
        for alt in schema["allOf"]:
            check(alt, value, where, out)
    if schema.get("nullable") and value is None:
        return out
    if "const" in schema and value != schema["const"]:
        out.append(f"{where}: {value!r} is not {schema['const']!r}")
    enum = schema.get("enum")
    if enum is not None and value not in enum:
        out.append(f"{where}: {value!r} is not one of {enum}")
    kind = schema.get("type")
    if kind is not None:
        ok = {"string": isinstance(value, str),
              "boolean": isinstance(value, bool),
              "integer": isinstance(value, int) and not isinstance(value, bool),
              "number": _is_number(value),
              "object": isinstance(value, dict),
              "array": isinstance(value, list),
              "null": value is None}.get(kind, True)
        if not ok:
            out.append(f"{where}: {type(value).__name__} is not {kind}")
            return out
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            out.append(f"{where}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append(f"{where}: longer than {schema['maxLength']}")
        pattern = schema.get("pattern")
        if pattern:
            import re
            if re.search(pattern, value) is None:
                out.append(f"{where}: does not match {pattern!r}")
        fmt = schema.get("format")
        if fmt and fmt not in KNOWN_FORMATS:
            raise UnknownWord(f"{where}: the format {fmt!r} is not known")
    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{where}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{where}: above {schema['maximum']}")
        if schema.get("exclusiveMinimum") is True and "minimum" in schema \
                and value <= schema["minimum"]:
            out.append(f"{where}: not above {schema['minimum']}")
        if schema.get("exclusiveMaximum") is True and "maximum" in schema \
                and value >= schema["maximum"]:
            out.append(f"{where}: not below {schema['maximum']}")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or ():
            if key not in value:
                out.append(f"{where}: no {key}")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    out.append(f"{where}: extra {key}")
        elif isinstance(schema.get("additionalProperties"), dict):
            for key, inner in value.items():
                if key not in props:
                    check(schema["additionalProperties"], inner,
                          f"{where}.{key}", out)
        for key, inner in props.items():
            if key in value:
                check(inner, value[key], f"{where}.{key}", out)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append(f"{where}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append(f"{where}: more than {schema['maxItems']} items")
        if schema.get("items"):
            for index, one in enumerate(value):
                check(schema["items"], one, f"{where}[{index}]", out)
    return out


def check_or_raise(schema, value, where="value"):
    problems = [one for one in check(schema, value, where)
                if not isinstance(one, UnknownWord)]
    return problems


def _resolve(node, doc, depth=0, seen=()):
    """Inline every `$ref` under the description's top-level `schemas`."""
    if depth > MAX_DEPTH or not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = str(node["$ref"]).rsplit("/", 1)[-1]
        if name in seen:
            return {"type": "object", "cycle": name}
        schemas = doc.get("schemas") or             (doc.get("components") or {}).get("schemas") or {}
        target = schemas.get(name)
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


def build(doc, others=()):
    """The table from the primary description, with every other version kept.

    Both the version the host published earlier and the one it publishes now are
    named: a call whose answer differs between them carries `answer_by_version`,
    so the adapter and the fake can play either.
    """
    info = doc.get("info") or {}
    others = [one for one in others]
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
        by_version = {}
        for other in others:
            other_version = ((other.get("info") or {}).get("version") or "?")
            node_other = (other.get("paths") or {}).get(route, {}).get(method)
            if node_other is None:
                continue
            answer_other = _answer(_schema(node_other), other)
            if answer_other != answer:
                by_version[other_version] = answer_other["ok"]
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
        if by_version:
            calls[name]["answer_by_version"] = by_version
    versions = [info.get("version")] + [
        (one.get("info") or {}).get("version") for one in others]
    return {
        "schema": "bvh.host_api_table/3",
        "api": {"title": info.get("title"), "version": info.get("version"),
                "versions": [one for one in versions if one],
                "envelope": list(ENVELOPE), "ok_code": OK_CODE,
                "description": (info.get("description") or "")[:200]},
        "calls": calls,
    }


def write(source, target, also=()):
    doc = json.loads(Path(source).read_text(encoding="utf-8"))
    others = [json.loads(Path(one).read_text(encoding="utf-8")) for one in also]
    table = build(doc, others)
    Path(target).write_text(json.dumps(table, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")
    return table


def load(path=None):
    """The committed table, checked for shape before anyone uses it."""
    path = Path(path) if path else TABLE
    table = json.loads(path.read_text(encoding="utf-8"))
    if table.get("schema") != "bvh.host_api_table/3":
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
    if len(argv) < 2:
        print("usage: host_api_table.py <host-api.json> <out.json> "
              "[<older-host-api.json> ...]")
        return 2
    table = write(argv[0], argv[1], argv[2:])
    print(json.dumps({"api": table["api"]["versions"],
                      "calls": sorted(table["calls"]),
                      "differences": {name: len(row["differences"])
                                      for name, row in table["calls"].items()
                                      if row["differences"]}},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
