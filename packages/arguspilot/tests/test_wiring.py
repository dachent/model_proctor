"""The owner-facing places over a real store: the governor's Done ask and the
Done answer; an answer answers one ask; an unreadable rule register refuses."""
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import done_ask  # noqa: E402
import gov.dispatch as dispatch  # noqa: E402
import gov_kit  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import ask  # noqa: E402


class Comment:
    def __init__(self, comment_id, author_id, body):
        self.comment_id = comment_id
        self.author_id = author_id
        self.body = body
        self.key = None
        self.at = ""


class Adapter:
    def __init__(self, comment):
        self.comment = comment

    def read_ticket(self, key):
        return mock.Mock(body="text", state="DONE")

    def read_comments(self, key):
        return [self.comment]


class Base(unittest.TestCase):
    def setUp(self):
        self.roots = gov_kit.Roots()
        self.addCleanup(self.roots.close)
        self.roots.migrated_store().close()
        self.ledger = ledger_module.Ledger.open(self.roots.db)
        self.addCleanup(self.ledger.close)
        self.register = grant_register.AuthorityRegister(self.ledger)

    def stores(self):
        return ask.stores_for(self.ledger, self.register,
                              repo=str(REPO_ROOT))

    def ask_done(self, ticket, marker, action="done"):
        question = {"id": "done:%s:%s" % (ticket, marker),
                    "kind": "authority", "subject": ticket,
                    "text": "Mark %s done for acceptance %s?" % (ticket, marker),
                    "options": ["approve", "leave"], "action": action}
        return ask.filter_ask({"kind": "question", "questions": [question]},
                              self.stores())


class DispatchQuestion(Base):
    def test_two_records_ask_twice_and_over_the_same_real_store(self):
        first = self.ask_done("TIKE-1", "a" * 12)
        self.assertEqual(first["refused"], [])
        ask_id = first["recorded"][0]
        ask.record_answer(self.stores(), subject="TIKE-1",
                          text="record-one", ask_id=ask_id)
        again = self.ask_done("TIKE-1", "a" * 12)
        self.assertEqual(again["refused"][0]["code"], "ask_already_answered")
        renewed = self.ask_done("TIKE-1", "b" * 12)
        self.assertEqual(renewed["refused"], [])

    def test_an_answer_on_the_ticket_does_not_answer_another_question(self):
        first = self.ask_done("TIKE-1", "a" * 12)
        ask.record_answer(self.stores(), subject="TIKE-1", text="record-one",
                          ask_id=first["recorded"][0])
        other = ask.filter_ask({"kind": "question", "questions": [{
            "id": "storage", "kind": "decision", "subject": "TIKE-1",
            "text": "Which storage for TIKE-1?", "options": ["blob", "folder"]}]},
            self.stores())
        self.assertEqual(other["refused"], [])

    def test_the_governor_records_its_ask_through_the_real_filter(self):
        with mock.patch.object(dispatch, "complete_lane",
                               return_value={"complete": True, "pr": 12}):
            payload = dispatch.ask_done(
                self.ledger, self.ledger.connection(), "TIKE-1",
                code_host=mock.Mock(),
                leases=mock.Mock(), repo="o/n", base_ref="main",
                lane="s9/a", branch="b", verified_sha="a" * 40,
                acceptance="text")
        self.assertEqual(payload["state"], "open")
        rows = self.ledger.connection().execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='ask'").fetchone()[0]
        self.assertEqual(rows, 1)


class DoneAnswer(Base):
    def test_the_answer_is_recorded_once_and_a_new_record_may_ask(self):
        first = self.ask_done("TIKE-1", "a" * 12)
        record_hash = "c" * 64
        gate = done_ask.DoneGate(
            self.ledger,
            Adapter(Comment("17", "owner", "DONE TIKE-1 " + record_hash)),
            self.register, writer=mock.Mock(), owner_account="owner")
        gate._answer("TIKE-1", "github:comment:17", record_hash)
        rows = self.ledger.connection().execute(
            "SELECT id, payload FROM events WHERE entity_type='answer'").fetchall()
        self.assertEqual(len(rows), 1)
        # the answer is recorded under DoneGate's own question key, which carries
        # the ask's occurrence (the withdrawn-ask rule); the filter's own ask
        # event is the completion read-back, not the question answered here
        question = done_ask.ask_key("TIKE-1", record_hash)
        self.assertIn(question, rows[0]["payload"])
        self.assertIn('"subject":"%s"' % question, rows[0]["payload"])
        gate._answer("TIKE-1", "github:comment:17", record_hash)
        self.assertEqual(self.ledger.connection().execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='answer'").fetchone()[0], 1)
        renewed = self.ask_done("TIKE-1", "b" * 12)
        self.assertEqual(renewed["refused"], [])


class RuleRegister(Base):
    def test_an_unreadable_rule_register_is_refused_by_name(self):
        with self.assertRaises(ask.AskRefused) as caught:
            ask.stores_for(self.ledger, self.register,
                           repo=str(Path(self.roots.tmp) / "no-rules"))
        self.assertTrue(caught.exception.code)
        self.assertIn("rule register", caught.exception.detail)


if __name__ == "__main__":
    unittest.main()
