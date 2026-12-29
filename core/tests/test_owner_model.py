#!/usr/bin/env python3
"""S2-P09 — the model test: the one invariant over random custody histories.

THE INVARIANT: a session is COMPLETE only if every message in EVERY file of its
custody folder is in the store and read.

The oracle is a plain list kept by this test, never the code under test: every
`(id, hash)` pair that ever stood in a file written into a custody folder —
temporary files included, and also a file left at a kill between the temporary
file and its rename. The hash is computed by the test's own plain reader over
the record's text. The script plays an agent and an operator over fixed seeds:
grow (a person's prompt, a host notice, a steer), cut, a half line cut inside a
multi-byte character, a rewrite, close, a close killed between the file and its
row, one killed between the temporary file and the rename, one killed between
the row and the close event, two closes interleaved, settle, capture the log or
a custody file, a folder an older row names, a listing error, a lane input. A
half line never follows a half line: the host does not write two in a row.

Two properties, checked after every step:
  P1  COMPLETE never while a pair that ever stood in a custody file is not in
      the store, or a stored id is neither read by the lane input nor unread.
  P2  from every state (no custody file is changed or deleted here) the named
      ways out — capture the file, settle, close, read — lead to COMPLETE.

Python 3.10, standard library only. The seeds are chosen by the operations they
cover, so the suite stays under 15 s; the same test run with 5,000 seeds of 6 to
10 steps is the recorded hand number.
"""
import hashlib
import json
import os
import random
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import owner_count  # noqa: E402
import owner_input  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"
LANE = ">> s1/ledger"
A = 1700000000000
HEBREW = "\u05e9\u05dc\u05d5\u05dd"


def prompt(msg_id, text="hello", origin="user", turn=0, at=1000):
    record = {"type": "turn.prompt", "agentId": "main",
              "input": [{"type": "text", "text": text}],
              "origin": {"kind": origin}, "turnId": turn, "time": at}
    if msg_id is not None:
        record["promptId"] = msg_id
    return record


def appended(msg_id, text="hello", origin="user", at=1000):
    return {"type": "context.append_message", "agentId": "main", "time": at,
            "message": {"role": "user", "id": msg_id,
                        "origin": {"kind": origin},
                        "content": [{"type": "text", "text": text}]}}


def steered(msg_id, text="hello", at=1000):
    return {"type": "prompt.steered", "agentId": "main", "messageId": msg_id,
            "promptIds": [msg_id],
            "content": [{"type": "text", "text": text}], "time": at}


def person(msg_id, text, at):
    return [prompt(msg_id, text, at=at), appended(msg_id, text, at=at)]


def plain_messages(raw):
    """The `(id, hash)` pairs a file holds, by the test's own plain reader.

    The hash is the identity of the content as the host writes it: text parts
    joined, non-text parts canonicalised, over the UTF-8 bytes.
    """
    out = set()
    for line in raw.split(b"\n"):
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        ids = set()
        for key in ("promptId", "messageId"):
            if isinstance(record.get(key), str):
                ids.add(record[key])
        for one in record.get("promptIds") or ():
            if isinstance(one, str):
                ids.add(one)
        message = record.get("message")
        if isinstance(message, dict) and isinstance(message.get("id"), str):
            ids.add(message["id"])
        if not ids:
            continue
        digest = plain_hash(record)
        for msg_id in ids:
            out.add((msg_id, digest))
    return out


def plain_hash(record):
    """One plain hash of one record's content, without the code under test."""
    kind = record.get("type")
    if kind in ("turn.prompt", "turn.steer"):
        parts = record.get("input")
    elif kind == "prompt.steered":
        parts = record.get("content")
    else:
        message = record.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
    if isinstance(parts, str):
        text, extra = parts, []
    elif isinstance(parts, list):
        text, extra = "", []
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "text" \
                    and isinstance(part.get("text"), str):
                text += part["text"]
            else:
                extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
    else:
        text, extra = "", []
    material = text if not extra else text + "\x01" + "\x00".join(extra)
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


class Host:
    def __call__(self, host_session_id):
        return {"session_id": host_session_id, "name": LANE}


class Model(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p09-model-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.control = schema.open_control(self.tmp / "state" / "control.db",
                                           create=True)
        self.addCleanup(self.control.close)
        self.trace = self.tmp / "s" / "trace.db"
        self.trace.parent.mkdir(parents=True)
        self.conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(self.conn.close)
        session_import.import_bootstrap(
            self.control, [{"name": LANE, "host_session_id": SESSION,
                            "bootstrap_line": 1}], Host())
        self.log_path = self.tmp / "wire.jsonl"
        self.custody = self.tmp / "custody"
        self.custody2 = self.tmp / "custody2"
        self.ever = set()

    # -- the agent ---------------------------------------------------------
    def folder(self, custody=None):
        return Path(custody or self.custody) / SESSION

    def log(self, records):
        self.log_path.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8")

    def capture(self, path=None):
        try:
            owner_input.capture(self.conn, SESSION, path or self.log_path,
                                final=True)
        except owner_input.CaptureRefused:
            pass

    def close(self, custody=None):
        try:
            return owner_count.close_session(
                self.control, self.conn, SESSION, self.log_path,
                custody or self.custody,
                screen=lambda _path: {"state": "clean"})
        except owner_count.CountRefused:
            return None

    def settle(self):
        try:
            return owner_count.settle_rewrite(self.control, SESSION, "owner", "ok")
        except owner_count.CountRefused:
            return None

    def kill(self, where):
        if where == "rename":
            replace, unlink = owner_count.os.replace, owner_count.os.unlink
            owner_count.os.replace = lambda *args: (_ for _ in ()).throw(
                KeyboardInterrupt())
            owner_count.os.unlink = lambda *args: None
            try:
                try:
                    owner_count.close_session(
                        self.control, self.conn, SESSION, self.log_path,
                        self.custody, screen=lambda _path: {"state": "clean"})
                except (KeyboardInterrupt, owner_count.CountRefused):
                    pass
            finally:
                owner_count.os.replace = replace
                owner_count.os.unlink = unlink
            return
        original = getattr(owner_count, where)

        def boom(*args, **kwargs):
            raise KeyboardInterrupt
        setattr(owner_count, where, boom)
        try:
            try:
                owner_count.close_session(
                    self.control, self.conn, SESSION, self.log_path,
                    self.custody)
            except (KeyboardInterrupt, owner_count.CountRefused):
                pass
        finally:
            setattr(owner_count, where, original)

    def older_row(self):
        """A folder an older row names: a tree from before the one-folder record."""
        body = self.log_path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        folder = self.folder(self.custody2)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("wire.jsonl.%s" % digest)
        path.write_bytes(body)
        row_id = "older:%s:%s" % (SESSION, digest)
        if self.control.execute("SELECT 1 FROM host_log_copies WHERE id=?",
                                (row_id,)).fetchone():
            return
        self.control.execute(
            "INSERT INTO host_log_copies(id, sid, path, sha256, bytes, copied_at, "
            "role_counts) VALUES(?, ?, ?, ?, ?, ?, NULL)",
            (row_id, SESSION, str(path), digest, len(body),
             "2026-01-01T00:00:00.000000"))
        self.control.commit()

    # -- the operator ------------------------------------------------------
    def pass_over(self, ids):
        return owner_count.evidence_pass(
            self.control, [{"session": SESSION, "trace": self.trace}],
            [{"session": SESSION, "ids": list(ids)}])

    def stored(self):
        return {row["message_id"]: row["text_hash"] for row in self.conn.execute(
            "SELECT message_id, text_hash FROM owner_messages")}

    def folders(self):
        return [self.folder(self.custody), self.folder(self.custody2)]

    def files(self):
        out = []
        for folder in self.folders():
            try:
                items = sorted(folder.iterdir())
            except OSError:
                continue
            out.extend(item for item in items if item.is_file())
        return out

    def observe(self):
        """Fill the oracle: every `(id, hash)` that ever stood in a custody file."""
        for path in self.files():
            self.ever |= plain_messages(path.read_bytes())

    # -- the properties ----------------------------------------------------
    def check(self, read_ids):
        self.observe()
        stored = self.stored()
        result = self.pass_over(read_ids)
        self.assertIsInstance(result, dict, result)
        if result["complete"]:
            missing = {pair for pair in self.ever
                       if stored.get(pair[0]) != pair[1]}
            self.assertEqual(missing, set(),
                             "COMPLETE while custody held %s"
                             % sorted(missing))
            unread = set(stored) - set(read_ids)
            self.assertEqual(unread, set(),
                             "COMPLETE while stored ids are unread: %s" % unread)
        return result

    def repair(self):
        """The named ways out: the host writes on, capture, settle, close, read."""
        raw = self.log_path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            self.log_path.write_bytes(raw[:raw.rfind(b"\n") + 1])
        self.capture()
        for path in self.files():
            self.capture(path)
        for _ in range(6):
            self.close()
            if self.settle() is not None:
                self.close()
        self.close()
        return self.check(sorted(self.stored()))

    # -- one seed ----------------------------------------------------------
    def play(self, seed, steps=None):
        rnd = random.Random(seed)
        messages = [("m-1", "t1", A)]
        number = 1

        def write():
            self.log(sum((person(*message) for message in messages), []))
        write()
        ops = []
        for _ in range(steps if steps is not None else rnd.randint(6, 10)):
            choices = ["grow", "grow", "cut", "rew", "half", "close",
                       "close", "nest", "settle", "cap", "cap", "file",
                       "folder", "killF", "killR", "killT", "nolist"]
            if ops and ops[-1] not in ("grow", "rew", "cut"):
                # the host writes a half line only at the end of a log it writes
                # whole: never appended after a cut, and never two in a row
                choices.remove("half")
            if owner_count._recorded_custody_folder(
                    self.control, SESSION) is None:
                choices.remove("folder")  # a second folder needs a row in force
            op = rnd.choice(choices)
            try:
                if op == "grow":
                    number += 1
                    kind = rnd.choice(["person", "task", "steer"])
                    msg = ("m-%d" % number, "t%d" % number, A + 1000 * number)
                    messages.append(msg)
                    if kind == "person":
                        write()
                    else:
                        records = sum((person(*one) for one in messages), [])
                        if kind == "task":
                            records.append(prompt(msg[0], msg[1], origin="task",
                                                  at=msg[2]))
                        else:
                            records.append(steered(msg[0], msg[1], at=msg[2]))
                        self.log(records)
                elif op == "cut":
                    # the host writes the log whole: a cut with nothing to drop
                    # still rewrites it, so no half line ever stands in the middle
                    if len(messages) > 1:
                        messages.pop(rnd.randrange(1, len(messages)))
                    write()
                elif op == "rew":
                    messages[0] = (messages[0][0], messages[0][1],
                                   messages[0][2] + 1)
                    write()
                elif op == "half":
                    line = json.dumps(prompt("h-%d" % number, HEBREW,
                                             at=A + 1000 * number),
                                      ensure_ascii=False).encode("utf-8")
                    cut = line[:line.index("\u05dc".encode("utf-8")) + 1]
                    self.log_path.write_bytes(self.log_path.read_bytes()
                                              + line + b"\n" + cut)
                elif op == "close":
                    self.close()
                elif op == "nest":
                    original = owner_count.compare

                    def inner(*args, **kwargs):
                        owner_count.compare = original
                        self.close()
                        return original(*args, **kwargs)
                    owner_count.compare = inner
                    try:
                        self.close()
                    finally:
                        owner_count.compare = original
                elif op == "settle":
                    self.settle()
                elif op == "cap":
                    self.capture()
                elif op == "file":
                    candidates = self.files()
                    if candidates:
                        self.capture(rnd.choice(candidates))
                elif op == "folder":
                    self.older_row()
                elif op in ("killF", "killT"):
                    # a close follows a log that has grown since the last one
                    number += 1
                    messages.append(("m-%d" % number, "t%d" % number,
                                     A + 1000 * number))
                    write()
                    self.kill("read_log" if op == "killF" else "rename")
                elif op == "killR":
                    self.kill("compare")
                elif op == "nolist":
                    real = os.scandir

                    def bad(path):
                        if Path(str(path)).name == SESSION:
                            raise PermissionError("no listing")
                        return real(path)
                    os.scandir = bad
                    try:
                        hidden = self.check(sorted(self.stored()))
                    finally:
                        os.scandir = real
                    self.assertFalse(hidden["complete"],
                                     "a folder that cannot be listed is a reason")
            except KeyboardInterrupt:
                pass
            ops.append(op)
            read_ids = sorted(self.stored())
            if rnd.random() < 0.4:
                read_ids = read_ids[:-1] if len(read_ids) > 1 else read_ids
            self.check(read_ids)
        done = self.repair()
        if not done["complete"]:
            # The one stated limit: a message captured from a line the host then
            # cut or rewrote away has no custody file to hold it. The pass names
            # it; nothing else may be left over.
            stray = sorted(set(self.stored())
                           - {msg_id for msg_id, _ in self.ever})
            self.assertTrue(stray, "seed %s after %s: %s"
                            % (seed, ops, done["reasons"]))
            known = sorted(set(self.stored())
                           | {msg_id for msg_id, _ in self.ever})

            def about_stray(reason):
                """A reason is excused only when every id it names is stray."""
                named = [one for one in known
                         if re.search(r"(?<![\w:.-])%s(?![\w:.-])"
                                      % re.escape(one), reason)]
                return bool(named) and all(one in stray for one in named)

            rest = [reason for reason in done["reasons"]
                    if not about_stray(reason)]
            self.assertEqual(rest, [], "seed %s after %s" % (seed, ops))
        return ops

    def test_the_invariant_over_fixed_seeds(self):
        # Chosen by the steps they cover, not by their number:
        #   39  settle, rew, grow, file, killT, cut, killF
        #   2   cut, close, cap, nest, close, killF
        #   3   half, cap, cap, grow, nest, nolist, nolist
        #   17  killR, folder, cap, grow, killF, file, killF, grow, close, nest
        # Together every step kind the model plays appears at least once.
        for seed in (39, 2, 3, 17):
            with self.subTest(seed=seed):
                self.reset()
                self.play(seed)

    def test_two_closes_interleaved(self):
        """A close started inside a close: the later event wins, by seq."""
        self.log(person("m-1", "t1", A))
        self.capture()
        self.close()
        self.log(person("m-1", "t1", A) + person("m-2", "t2", A + 2000))
        original = owner_count.compare

        def inner(*args, **kwargs):
            owner_count.compare = original
            self.close()
            return original(*args, **kwargs)
        owner_count.compare = inner
        try:
            self.close()
        finally:
            owner_count.compare = original
        result = self.repair()
        self.assertTrue(result["complete"], result["reasons"])


if __name__ == "__main__":
    unittest.main()
