#!/usr/bin/env python3
"""brief — the worker's brief on disk and the argv it travels in (RUN-2).

A brief is the text a worker is given: many lines, an output file it must fill,
the limits it runs under and the session it belongs to. Two failure shapes this
module closes, both named by sprint 1's delegate:

* `prompt_delivery: "argument"` (`harnesses/kimi-code/delegate/delegate.py:612`)
  puts the whole brief on the command line (`main`, `:2170`), where Windows caps
  the line at 8191 characters and truncates it silently;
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
  * **It names its own parts, and they read back the same.** The header carries
    the relay id, the session id, the output file and the limits. A session id
    is one line, an output file is one line, and a limit value that holds a
    space is written quoted, so `read()` returns what `write()` was given; a
    value that cannot be written so (a quote, a line break) is refused instead
    of being written cut.
  * **Two sessions with one name stay apart.** The relay id is derived from the
    session id, the name, the output file, the limits and the body, so two
    relays of one lane with the same display name get different files, ids and
    digests.
  * **`argument` delivery is refused** (`brief_delivery_refused`), and an argv
    element of 8191 characters or more is refused (`argv_too_long`): Windows'
    command line limit is where a brief would be cut, and the refusal names the
    position and the length, never the text.
  * **A batch file or a shell is refused as the target.** A `.cmd`/`.bat` file
    (also one spelled with trailing spaces or a dot) cannot be started by
    `CreateProcess`, and handing it to a shell cannot be made safe: `cmd.exe`
    strips quotes, expands `%VAR%`, eats `^`, and splits on `&` — a reviewer ran
    real batch files and got `R&D` cut to `R` and `D` run as a command. So this
    module offers **no shell form**: the refusal names the program to use
    instead (`python`, `node`, `kimi.exe`). `cmd.exe` and PowerShell as the
    target are refused for the same reason (`shell_target_refused`).

CLI (for the control registry's seeds; a library for `run_lease.py`):
  python packages/arguspilot/brief.py write --text-file PATH --folder DIR
      --session-id ID --output FILE (--limit NAME=VALUE)... [--name NAME] [--json]
  python packages/arguspilot/brief.py argv --target PATH [--arg A]... [--json]
Exit 0 = written (or a legal argv); 4 = refused, with the code in the JSON
report; 2 = usage.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import re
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
CONTROLS = ("ctl-run-2-brief-parts", "ctl-run-2-argv-target")
BOM = b"\xef\xbb\xbf"
# Windows caps one command line at 8191 characters; here that is the exclusive
# ceiling for one element, so 8190 is the last legal length.
MAX_ARGV_CHARS = 8191
DELIVERIES = ("file", "stdin")
# A batch file, however it is spelled (a trailing space or dot survives a naive
# suffix test and reaches the file system as the same file).
BATCH_SUFFIXES = (".cmd", ".bat")
SHELL_TARGETS = ("cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh",
                 "pwsh.exe")
LIMIT_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
# An id or a name is a token: one line, at most 120 characters.
SESSION_TOKEN_LIMIT = 120
SESSION_TOKEN = re.compile(r"^[^\x00-\x1f\x7f]{1,%d}$" % SESSION_TOKEN_LIMIT)
# A path is one line without control characters, as long as Windows takes (S5).
PATH_LINE = re.compile(r"^[^\x00-\x1f\x7f]+$")
EXIT_OK = 0
EXIT_REFUSED = 4
# a limit whose value holds whitespace is written quoted, and read back quoted
LIMIT_ITEM = re.compile(r'([A-Za-z0-9_.-]+)="([^"]*)"|([A-Za-z0-9_.-]+)=(\S*)')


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


def _one_line(value, what):
    """A header value: one non-empty line, no control characters, no length rule.

    A path is a path (S5): the 120-character rule is for ids and names, which
    land on a command line and in a log column, not for an output file.
    """
    if not isinstance(value, str) or not value.strip():
        raise BriefRefused("brief_incomplete", f"the brief names no {what}")
    if not PATH_LINE.match(value):
        raise BriefRefused(
            "brief_incomplete",
            f"the {what} is not one line without control characters (a line "
            f"break in the header would split it)")
    return value


def _token(value, what):
    """A header token (a session id, a name): one line, at most 120 characters."""
    _one_line(value, what)
    if not SESSION_TOKEN.match(value):
        raise BriefRefused(
            "brief_incomplete",
            f"the {what} is longer than {SESSION_TOKEN_LIMIT} characters; an id "
            f"or a name is a token, not a path")
    return value


def _limits(limits):
    """The limits as their rendered items; each reads back as it was given."""
    if not hasattr(limits, "items") or not limits:
        raise BriefRefused("brief_incomplete",
                           "the brief names no limits (it must say what bounds "
                           "the run)")
    rendered = []
    for name, value in sorted(limits.items()):
        if not isinstance(name, str) or not LIMIT_NAME.match(name):
            raise BriefRefused("brief_incomplete",
                               f"limit {name!r} is not a name (letters, digits, "
                               f"'.', '_' and '-')")
        text = str(value)
        if not text.strip():
            raise BriefRefused("brief_incomplete", f"limit {name!r} has no value")
        if '"' in text or "\n" in text or "\r" in text:
            raise BriefRefused(
                "brief_incomplete",
                f"limit {name!r} holds a quote or a line break, which cannot be "
                f"written so that it reads back the same")
        rendered.append(f'{name}="{text}"' if any(one.isspace() for one in text)
                        else f"{name}={text}")
    return rendered


def _relay_id(session_id, name, output_file, limits, body):
    """A relay id from every part that makes two briefs different."""
    material = "\n".join([session_id, name or "", output_file] + limits + [body])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def render(text, *, session_id, output_file, limits, name=None):
    """The brief's document bytes (UTF-8, no BOM, LF) and its relay id."""
    if not isinstance(text, str) or not text.strip():
        raise BriefRefused("brief_empty", "the brief has no text")
    if "\x00" in text:
        raise BriefRefused("brief_empty", "the brief carries a NUL byte")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BriefRefused(
            "brief_unencodable",
            f"the brief cannot be written as UTF-8 ({exc.reason} at "
            f"{exc.start}); a lone surrogate is not text") from None
    if name is not None:
        name = _token(name, "name")
    session_id = _token(session_id, "session id")
    output_file = _one_line(output_file, "output file")
    rendered = _limits(limits)
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    if not body.endswith("\n"):
        body += "\n"
    try:
        relay_id = _relay_id(session_id, name, output_file, rendered, body)
    except UnicodeEncodeError as exc:
        # Before the document is built: a lone surrogate in any header value is
        # not text, and it would otherwise escape as a raw encode error (N3).
        raise BriefRefused(
            "brief_unencodable",
            f"the brief cannot be written as UTF-8 ({exc.reason} at "
            f"{exc.start}); a lone surrogate is not text") from None
    head = [f"# brief {relay_id}", f"schema: {SCHEMA}",
            f"session: {session_id}"]
    if name:
        head.append(f"name: {name}")
    head.extend([f"output: {output_file}", f"limits: {' '.join(rendered)}", ""])
    document = "\n".join(head) + "\n" + body
    try:
        return document.encode("utf-8"), relay_id
    except UnicodeEncodeError as exc:
        raise BriefRefused(
            "brief_unencodable",
            f"the brief cannot be written as UTF-8 ({exc.reason} at "
            f"{exc.start}); a lone surrogate is not text") from None


def write(text, folder, *, session_id, output_file, limits, name=None):
    """Write one brief into `folder`, read its digest back, and return it."""
    document, relay_id = render(text, session_id=session_id,
                                output_file=output_file, limits=limits,
                                name=name)
    target_folder = Path(folder).resolve()
    try:
        if target_folder.exists() and not target_folder.is_dir():
            raise BriefRefused("brief_unwritable",
                               f"{target_folder} is not a folder")
        target_folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BriefRefused(
            "brief_unwritable",
            f"{target_folder}: {type(exc).__name__}: {exc}") from None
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
    """The kept brief's digest: its exact bytes (`receipt_store.file_hash`).

    A generated, kept file is hashed as it stands (R24: one changed byte is
    found); the CRLF/LF folding `interface_freeze` applies belongs to tracked
    source files, not to this one.
    """
    import receipt_store
    try:
        return receipt_store.file_hash(path)
    except Exception as exc:                   # noqa: BLE001 - one refusal
        raise BriefRefused("brief_unreadable",
                           f"{path}: {getattr(exc, 'detail', None) or exc}") from None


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


def _limits_from(text):
    """`limits:` line back to a mapping, quoted items included."""
    out = {}
    for match in LIMIT_ITEM.finditer(text or ""):
        if match.group(1) is not None:
            out[match.group(1)] = match.group(2)
        else:
            out[match.group(3)] = match.group(4)
    return out


def read(path):
    """The brief's own parts; a header without one of them is refused."""
    path = Path(path)
    try:
        document = interface_freeze.canonical_bytes(path).decode("utf-8")
    except interface_freeze.FreezeRefused as exc:
        raise BriefRefused("brief_unreadable", f"{path}: {exc}") from None
    except (OSError, ValueError) as exc:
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
             "limits": _limits_from(head.get("limits"))}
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


def _plain_suffix(name):
    """The suffix of a name with trailing spaces and dots removed."""
    return Path(name.rstrip(" .")).suffix.lower()


def _is_shell(target):
    return Path(target.rstrip(" .")).name.lower() in SHELL_TARGETS


def argv(target, args=()):
    """The child's argv, with Windows' two traps refused before any spawn.

    `argv_too_long` for any element of 8191 characters or more (the index and
    the length are named, the text is not); `cmd_target_refused` for a batch
    file, `shell_target_refused` for a shell, each with the program to name
    instead. There is no shell form: a shell cannot pass a brief's text safely.
    """
    if not isinstance(target, str) or not target.strip():
        raise BriefRefused("argv_target_missing", "the argv names no target")
    advice = ("name the program itself (python, node, kimi.exe) and let it read "
              "the brief")
    if _plain_suffix(target) in BATCH_SUFFIXES:
        raise BriefRefused(
            "cmd_target_refused",
            f"{Path(target.rstrip(' .')).name!r} is a batch file; CreateProcess "
            f"cannot start it and a shell cannot pass a brief to it safely: "
            f"{advice}")
    if _is_shell(target):
        raise BriefRefused(
            "shell_target_refused",
            f"{Path(target.rstrip(' .')).name!r} is a shell; a command line "
            f"through one is cut at quotes, %VARS%, carets and ampersands: "
            f"{advice}")
    built = [target] + [str(item) for item in args]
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
    builder.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if given is None else list(given))
    try:
        if args.verb == "argv":
            built = argv(args.target, args.arg)
            report = {"ok": True, "code": None, "argv": built}
            print(json.dumps(report, indent=2) if args.json
                  else " ".join(built))
            return EXIT_OK
        limits = {}
        for item in args.limit:
            name, _sep, value = item.partition("=")
            limits[name] = value
        try:
            text = Path(args.text_file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise BriefRefused(
                "brief_unreadable",
                f"{args.text_file}: {type(exc).__name__}: {exc}") from None
        brief = write(text, args.folder, session_id=args.session_id,
                      output_file=args.output, limits=limits, name=args.name)
    except BriefRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail},
                         indent=2))
        return EXIT_REFUSED
    report = dict(brief.as_dict(), ok=True, code=None)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"brief {brief.relay_id}: {brief.path} sha256 {brief.digest}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
