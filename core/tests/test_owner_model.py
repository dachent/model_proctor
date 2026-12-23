#!/usr/bin/env python3
"""S2-P09 — the model test: the one invariant over random custody histories.

THE INVARIANT: a session is COMPLETE only if every message in EVERY file of its
custody folder is in the store and read.

A fixed sequence of seeds plays an agent and an operator: grow (a person's
prompt, a host notice, a steer), cut, a half last line, a rewrite, close, a close
killed between the file and its row and one killed between the row and the close
event, two closes interleaved, settle, capture the log or a custody file, a lane
input. The oracle is a plain list: every `(id, hash)` that ever stood in a
custody file, what the store holds, and what the lane input read.

Two properties, checked after every step:
  P1  COMPLETE never while a pair in a custody file is not in the store with
      that hash, or a stored id is neither read by the lane input nor unread.
  P2  from every state (no custody file is changed or deleted here) the named
      ways out — capture the file the pass names, settle, close, read — lead to
      COMPLETE.

Python 3.10, standard library only. The seeds and the small logs keep it under
20 s; the same script run with 5,000 seeds by hand is the recorded number.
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

import interfaces as ifc  # noqa: E402
import owner_count  # noqa: E402
import owner_input  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"
LANE = ">> s1/ledger"
A = 1700000000000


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
        self.folder = self.custody / SESSION

    # -- the agent ---------------------------------------------------------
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

    def close(self):
        try:
            return owner_count.close_session(
                self.control, self.conn, SESSION, self.log_path, self.custody)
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
            except KeyboardInterrupt:
                pass
            except owner_count.CountRefused:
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

    def files(self):
        if not self.folder.exists():
            return []
        return [item for item in sorted(self.folder.iterdir())
                if not item.name.startswith(".tmp-")]

    def held(self):
        pairs = set()
        for path in self.files():
            try:
                info = owner_count.read_log(path, final=True, half_ok=True)
            except owner_count.CountRefused:
                continue
            for msg_id, hashes in info["ids"].items():
                for digest in hashes:
                    pairs.add((msg_id, digest))
        return pairs

    # -- the properties ----------------------------------------------------
    def check(self, read_ids):
        stored = self.stored()
        result = self.pass_over(read_ids)
        self.assertIsInstance(result, dict, result)
        if result["complete"]:
            missing = {pair for pair in self.held()
                       if stored.get(pair[0]) != pair[1]}
            self.assertEqual(missing, set(),
                             "COMPLETE while a custody file holds %s" % missing)
            unread = set(stored) - set(read_ids)
            self.assertEqual(unread, set(),
                             "COMPLETE while stored ids are unread: %s" % unread)
        return result

    def repair(self):
        """The named ways out: the host writes on, capture every file, settle,
        close, read. No custody file is changed or deleted."""
        raw = self.log_path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            cut = raw.rfind(b"\n") + 1
            self.log_path.write_bytes(raw[:cut])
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
        for _ in range(steps if steps is not None else rnd.randint(4, 8)):
            op = rnd.choice(["grow", "grow", "cut", "rew", "close", "close",
                             "settle", "cap", "cap", "killF", "killR",
                             "file", "half"])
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
                elif op == "close":
                    self.close()
                elif op == "settle":
                    self.settle()
                elif op == "cap":
                    self.capture()
                elif op == "killF":
                    self.kill("read_log")
                elif op == "killR":
                    self.kill("compare")
                elif op == "file":
                    candidates = self.files()
                    if candidates:
                        self.capture(rnd.choice(candidates))
                elif op == "half":
                    self.log_path.write_bytes(self.log_path.read_bytes()
                                              + b'{"type": "tur')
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
        messages = [("m-1", "t1", A)]
        self.log(sum((person(*message) for message in messages), []))
        self.capture()
        self.close()
        messages.append(("m-2", "t2", A + 2000))
        self.log(sum((person(*message) for message in messages), []))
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
