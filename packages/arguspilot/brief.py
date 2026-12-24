#!/usr/bin/env python3
"""brief — the worker's brief on disk and the argv wrappers around it (RUN-2).

A brief is the text a worker is given: many lines, an output file it must fill,
the limits it runs under and the session it belongs to. Two failure shapes this
module closes, both named by sprint 1's delegate:

* `prompt_delivery: "argument"` (`harnesses/kimi-code/delegate/delegate.py:612`)
  puts the whole brief on the command line (`main`, `:2170`), where Windows
  caps the line at 8191 characters and truncates it silently;
* a brief written with a BOM, or with CRLF in one checkout and LF in another,
  hashes differently on two machines, so "the brief arrived unaltered" cannot be
  checked.

The rules:

  * **The file is the brief.** `write()` renders one UTF-8 document with no BOM
    and LF line endings, writes it named after its own relay id, then reads the
    digest back **from the file** — `core/interface_freeze.canonical_hash`, so a
    BOM is stripped and CRLF and LF are one document, and one changed byte is a
    different digest. The digest is never of an in-memory string
    (`interface_freeze.canonical_bytes`:105, `canonical_hash`:117 — reused, not
    reimplemented).
  * **It names its own parts.** The header carries the relay id, the session id,
    the output file and the limits; `read()` refuses a brief whose header is
    missing one (`brief_incomplete`), so a caller cannot deliver a brief that
    does not say what to write or where.
  * **Two sessions with one name stay apart.** The relay id is derived from the
    session id, the output file, the limits and the body, so two relays of one
    lane with the same display name get different files, different ids and
    different digests.
  * **`argument` delivery is refused** (`brief_delivery_refused`), and an argv
    element of 8191 characters or more is refused (`argv_too_long`): Windows'
    command line limit is where a brief would be cut, and the refusal names the
    position and the length, never the text.
  * **A `.cmd`/`.bat` target is refused** unless the caller asks for the shell
    form (`cmd_target_refused`). `CreateProcess` cannot start a batch file; a
    launcher that hands one to it fails at spawn time or runs it through
    whatever shell happens to be current. `argv(..., shell_form=True)` builds
    `cmd.exe /c <target>` explicitly, which is what the refusal names.

CLI (for the control registry's seeds; a library for `run_lease.py`):
  python packages/arguspilot/brief.py write --text-file PATH --folder DIR
      --session-id ID --output FILE (--limit NAME=VALUE)... [--name NAME] [--json]
  python packages/arguspilot/brief.py argv --target PATH [--arg A]... [--shell-form]
Exit 0 = the brief was written and its digest read back; 4 = refused; 2 = usage.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _path in (str(_ROOT / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interface_freeze  # noqa: E402

SCHEMA = "bvh.brief/1"
# The controls this module ships, read by core/control_registry.py.
CONTROLS = ("ctl-run-2-brief-parts", "ctl-run-2-argv-window")
BOM = b"\xef\xbb\xbf"
# Windows caps one command line at 8191 characters; here that is the exclusive
# ceiling for one element, so 8190 is the last legal length.
MAX_ARGV_CHARS = 8191
DELIVERIES = ("file", "stdin")
SHELL_TARGETS = (".cmd", ".bat")
SHELL_EXE = "cmd.exe"
EXIT_OK = 0
EXIT_REFUSED = 4


class BriefRefused(RuntimeError):
    """The brief or the argv it would travel in is not acceptable."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class Brief:
    """One written brief: where it is, what it hashes to, and what it names."""

    def __init__(self, path, digest, relay_id, session_id, output_file, limits):
        self.path = Path(path)
        self.digest = digest
        self.relay_id = relay_id
        self.session_id = session_id
        self.output_file = output_file
        self.limits = dict(limits)

    def as_dict(self):
        return {"schema": SCHEMA, "path": str(self.path), "digest": self.digest,
                "relay_id": self.relay_id, "session_id": self.session_id,
                "output": self.output_file, "limits": self.limits}


def _text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise BriefRefused("brief_incomplete", f"the brief names no {what}")
    return value


def _limits(limits):
    """The limits as one rendered line; at least one, each name=value non-empty."""
    if not hasattr(limits, "items") or not limits:
        raise BriefRefused("brief_incomplete",
                           "the brief names no limits (it must say what bounds "
                           "the run)")
    rendered = []
    for name, value in sorted(limits.items()):
        if not isinstance(name, str) or not name.strip():
            raise BriefRefused("brief_incomplete", "a limit has no name")
        text = str(value)
        if not text.strip() or "\n" in text:
            raise BriefRefused("brief_incomplete",
                               f"limit {name!r} has no value")
        rendered.append(f"{name}={text}")
    return rendered


def _relay_id(session_id, output_file, limits, body):
    """A relay id from every part that makes two briefs different."""
    material = "\n".join([session_id, output_file] + limits + [body])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def render(text, *, session_id, output_file, limits, name=None):
    """The brief's document bytes (UTF-8, no BOM, LF) and its relay id."""
    if not isinstance(text, str) or not text.strip():
        raise BriefRefused("brief_empty", "the brief has no text")
    if "\x00" in text:
        raise BriefRefused("brief_empty", "the brief carries a NUL byte")
    session_id = _text(session_id, "session id")
    output_file = _text(output_file, "output file")
    rendered = _limits(limits)
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    if not body.endswith("\n"):
        body += "\n"
    relay_id = _relay_id(session_id, output_file, rendered, body)
    head = [f"# brief {relay_id}", f"schema: {SCHEMA}",
            f"session: {session_id}"]
    if name:
        head.append(f"name: {name}")
    head.extend([f"output: {output_file}", f"limits: {' '.join(rendered)}", ""])
    document = "\n".join(head) + "\n" + body
    return document.encode("utf-8"), relay_id


def write(text, folder, *, session_id, output_file, limits, name=None):
    """Write one brief into `folder`, read its digest back, and return it."""
    document, relay_id = render(text, session_id=session_id,
                               output_file=output_file, limits=limits, name=name)
    target_folder = Path(folder)
    target_folder.mkdir(parents=True, exist_ok=True)
    path = target_folder / f"brief-{relay_id}.md"
    try:
        path.write_bytes(document)
    except OSError as exc:
        raise BriefRefused("brief_unwritable",
                           f"{path}: {type(exc).__name__}: {exc}") from None
    expected = hashlib.sha256(document).hexdigest()
    digest = digest_of(path)
    if digest != expected:
        raise BriefRefused(
            "brief_digest_mismatch",
            f"{path}: wrote {expected[:12]}..., read back {digest[:12]}...")
    return Brief(path, digest, relay_id, session_id, output_file, limits)


def digest_of(path):
    """The brief's digest through the frozen rule: BOM stripped, CRLF is LF."""
    try:
        return interface_freeze.canonical_hash(path)
    except interface_freeze.FreezeRefused as exc:
        raise BriefRefused("brief_unreadable", f"{path}: {exc}") from None
    except OSError as exc:
        raise BriefRefused("brief_unreadable",
                           f"{path}: {type(exc).__name__}: {exc}") from None


def verify(path, expected):
    """The digest, or `brief_digest_mismatch` naming both."""
    found = digest_of(path)
    if found != expected:
        raise BriefRefused("brief_digest_mismatch",
                           f"{path}: expected {expected[:12]}..., found "
                           f"{found[:12]}...")
    return found


def matches(path, expected):
    try:
        return digest_of(path) == expected
    except BriefRefused:
        return False


def read(path):
    """The brief's own parts; a header without one of them is refused."""
    path = Path(path)
    try:
        document = interface_freeze.canonical_bytes(path).decode("utf-8")
    except interface_freeze.FreezeRefused as exc:
        raise BriefRefused("brief_unreadable", f"{path}: {exc}") from None
    except OSError as exc:
        raise BriefRefused("brief_unreadable",
                           f"{path}: {type(exc).__name__}: {exc}") from None
    lines = document.split("\n")
    if not lines or not lines[0].startswith("# brief "):
        raise BriefRefused("brief_shape", f"{path}: no brief header")
    head = {}
    split = None
    for index in range(1, len(lines)):
        line = lines[index]
        if not line.strip():
            split = index
            break
        name, _sep, value = line.partition(": ")
        head[name] = value
    if split is None:
        raise BriefRefused("brief_shape",
                           f"{path}: the header runs into the body")
    parts = {"relay_id": lines[0][len("# brief "):].strip(),
             "session_id": head.get("session"),
             "name": head.get("name"),
             "output": head.get("output"),
             "limits": dict(
                 item.partition("=")[::2] for item in
                 (head.get("limits") or "").split() if "=" in item)}
    for key in ("session_id", "output", "limits"):
        if not parts[key]:
            raise BriefRefused("brief_incomplete",
                               f"{path}: the brief names no "
                               f"{key.replace('_id', ' id')}")
    parts["body"] = "\n".join(lines[split + 1:])
    parts["digest"] = digest_of(path)
    parts["path"] = str(path)
    return parts


def delivery(value):
    """The delivery form, or a refusal: `argument` puts the brief on the command line."""
    if value == "argument":
        raise BriefRefused(
            "brief_delivery_refused",
            "argument delivery appends the whole brief to argv, where Windows "
            "cuts the line at 8191 characters; the brief travels as a file")
    if value not in DELIVERIES:
        raise BriefRefused("brief_delivery_refused",
                           f"{value!r} is not one of {list(DELIVERIES)}")
    return value


def argv(target, args=(), shell_form=False):
    """The child's argv, with the two Windows rules applied before any spawn.

    `argv_too_long` for any element of 8191 characters or more (the index and
    the length are named, the text is not); `cmd_target_refused` for a
    `.cmd`/`.bat` target outside the shell form.
    """
    if not isinstance(target, str) or not target.strip():
        raise BriefRefused("argv_target_missing", "the argv names no target")
    pieces = [str(item) for item in args]
    suffix = Path(target).suffix.lower()
    if suffix in SHELL_TARGETS:
        if not shell_form:
            raise BriefRefused(
                "cmd_target_refused",
                f"{Path(target).name!r} is a batch file; CreateProcess cannot "
                f"start it, so it travels as [{SHELL_EXE}, '/c', target] "
                f"(shell_form=True) or not at all")
        built = [SHELL_EXE, "/c", target] + pieces
    else:
        built = [target] + pieces
    for index, element in enumerate(built):
        if len(element) >= MAX_ARGV_CHARS:
            raise BriefRefused(
                "argv_too_long",
                f"argv[{index}] is {len(element)} characters; the ceiling is "
                f"{MAX_ARGV_CHARS - 1}")
    return built


def main(given=None):
    parser = argparse.ArgumentParser(description="Write a brief, or build an argv.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    writer = verbs.add_parser("write", help="write one brief and read its digest back")
    writer.add_argument("--text-file", required=True, help="the brief's text")
    writer.add_argument("--folder", required=True, help="where the brief is written")
    writer.add_argument("--session-id", required=True)
    writer.add_argument("--output", required=True, help="the file the worker fills")
    writer.add_argument("--limit", action="append", default=[],
                        metavar="NAME=VALUE")
    writer.add_argument("--name", default=None, help="the lane's display name")
    writer.add_argument("--json", action="store_true")
    builder = verbs.add_parser("argv", help="build a child's argv, or refuse it")
    builder.add_argument("--target", required=True)
    builder.add_argument("--arg", action="append", default=[])
    builder.add_argument("--shell-form", action="store_true")
    builder.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if given is None else list(given))
    try:
        if args.verb == "argv":
            built = argv(args.target, args.arg, shell_form=args.shell_form)
            report = {"ok": True, "code": None, "argv": built}
            print(json.dumps(report, indent=2) if args.json
                  else " ".join(built))
            return EXIT_OK
        limits = {}
        for item in args.limit:
            name, _sep, value = item.partition("=")
            limits[name] = value
        text = Path(args.text_file).read_text(encoding="utf-8-sig")
        brief = write(text, args.folder, session_id=args.session_id,
                      output_file=args.output, limits=limits, name=args.name)
    except BriefRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail},
                         indent=2))
        return EXIT_REFUSED
    except OSError as exc:
        print(json.dumps({"ok": False, "code": "brief_unreadable",
                          "detail": f"{type(exc).__name__}: {exc}"}, indent=2))
        return EXIT_REFUSED
    report = dict(brief.as_dict(), ok=True, code=None)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"brief {brief.relay_id}: {brief.path} sha256 {brief.digest}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
