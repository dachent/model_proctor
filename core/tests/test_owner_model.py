#!/usr/bin/env python3
"""S2-P09 — the model test: the one invariant over random custody histories.

THE INVARIANT: a session is COMPLETE only if every message in EVERY file of its
custody folder is in the store and read.

The oracle is a plain list kept by this test, never the code under test: every
`id` that ever stood in a file written into a custody folder (temporary files
included, also at a kill between the temp file and the rename). The script plays
an agent and an operator over fixed seeds: grow (a person's prompt, a host
notice, a steer), cut, a half line cut inside a multi-byte character, a rewrite,
close, a close killed between the file and its row and one killed between the row
and the close event, two closes interleaved, settle, capture the log or a custody
file, a second custody folder, a listing error, a lane input.

Two properties, checked after every step:
  P1  COMPLETE never while an id that ever stood in a custody file is not in the
      store, or a stored id is neither read by the lane input nor unread.
  P2  from every state (no custody file is changed or deleted here) the named
      ways out — capture the file, settle, close, read — lead to COMPLETE.

Python 3.10, standard library only. Fixed seeds keep the suite under 20 s; the
same test run with 5,000 seeds by hand is the recorded number.
"""
import hashlib
import json
import random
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


def plain_ids(raw):
    """The message ids a file holds, by plain JSON — the oracle's own reader."""
    out = set()
    for line in raw.split(b"\n"):
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        for key in ("promptId", "messageId"):
            if isinstance(record.get(key), str):
                out.add(record[key])
        for one in record.get("promptIds") or ():
            if isinstance(one, str):
                out.add(one)
        message = record.get("message")
        if isinstance(message, dict) and isinstance(message.get("id"), str):
            out.add(message["id"])
    return out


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
                custody or self.custody)
        except owner_count.CountRefused:
            return None

    def settle(self):
        try:
            return owner_count.settle_rewrite(self.control, SESSION, "owner", "ok")
        except owner_count.CountRefused:
            return None

    def kill(self, where):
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
        """Fill the oracle: every id that ever stood in a custody file."""
        for path in self.files():
            self.ever |= plain_ids(path.read_bytes())

    # -- the properties ----------------------------------------------------
    def check(self, read_ids):
        self.observe()
        stored = self.stored()
        result = self.pass_over(read_ids)
        self.assertIsInstance(result, dict, result)
        if result["complete"]:
            missing = self.ever - set(stored)
            self.assertEqual(missing, set(),
                             "COMPLETE while custody held %s" % missing)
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
            op = rnd.choice(["grow", "grow", "cut", "rew", "half", "close",
                             "close", "nest", "settle", "cap", "cap", "file",
                             "folder", "killF", "killR", "nolist"])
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
                    self.close(self.custody2)
                elif op == "killF":
                    self.kill("read_log")
                elif op == "killR":
                    self.kill("compare")
                elif op == "nolist":
                    real = Path.iterdir

                    def bad(path):
                        if path.name == SESSION:
                            raise PermissionError("no listing")
                        return real(path)
                    Path.iterdir = bad
                    try:
                        hidden = self.check(sorted(self.stored()))
                    finally:
                        Path.iterdir = real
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
        self.assertTrue(done["complete"],
                        "seed %s after %s: %s" % (seed, ops, done["reasons"]))
        return ops

    def test_the_invariant_over_fixed_seeds(self):
        for seed in (1, 2, 3, 5, 8):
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
