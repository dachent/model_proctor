"""The owner-facing places: what goes through the filter, and what is a notice."""
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import done_ask  # noqa: E402
import gov.dispatch as dispatch  # noqa: E402
import ask  # noqa: E402


class DispatchQuestion(unittest.TestCase):
    def test_the_governors_done_ask_goes_through_the_filter(self):
        calls = []

        def fake_filter(one, stores, **options):
            calls.append((one, options))
            return {"refused": [], "rendered": "QUESTION"}

        with mock.patch.object(dispatch, "complete_lane",
                               return_value={"complete": True, "pr": 12}), \
                mock.patch.object(ask, "filter_ask", fake_filter), \
                mock.patch.object(ask, "stores_for", return_value={}), \
                mock.patch.object(dispatch, "_append"), \
                mock.patch.object(dispatch, "_next", return_value=1), \
                mock.patch.object(dispatch, "clock") as clock:
            clock.now.return_value = "2026-12-25T10:00:00"
            payload = dispatch.ask_done(
                mock.Mock(connection=mock.Mock()), mock.Mock(),
                "TIKE-1", code_host=mock.Mock(), leases=mock.Mock(),
                repo="org/name", base_ref="main", lane="s9/a",
                branch="b", verified_sha="a" * 40, acceptance="text")
        self.assertEqual(payload["state"], "open")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["questions"][0]["kind"], "authority")
        self.assertEqual(calls[0][0]["questions"][0]["action"], "done")

    def test_a_refused_question_stops_the_governors_ask(self):
        with mock.patch.object(dispatch, "complete_lane",
                               return_value={"complete": True, "pr": 12}), \
                mock.patch.object(ask, "filter_ask",
                                  return_value={"refused": [{
                                      "id": "done:TIKE-1",
                                      "code": "ask_action_unknown",
                                      "detail": "no"}]}), \
                mock.patch.object(ask, "stores_for", return_value={}), \
                mock.patch.object(dispatch, "_append"), \
                mock.patch.object(dispatch, "_next", return_value=1):
            with self.assertRaises(dispatch.DispatchRefused) as caught:
                dispatch.ask_done(
                    mock.Mock(connection=mock.Mock()), mock.Mock(), "TIKE-1",
                    code_host=mock.Mock(), leases=mock.Mock(), repo="o/n",
                    base_ref="main", lane="s9/a", branch="b",
                    verified_sha="a" * 40, acceptance="text")
        self.assertEqual(caught.exception.code, "ask_action_unknown")


class DoneAnswer(unittest.TestCase):
    def test_the_owners_answer_is_recorded_where_the_comment_is_read(self):
        recorded = []

        class Adapter:
            @staticmethod
            def read_ticket(ticket):
                return mock.Mock()

            @staticmethod
            def read_comments(ticket):
                return [mock.Mock(comment_id="17", author_id="owner")]

        ledger = mock.Mock()
        ledger.connection.return_value = mock.Mock()
        register = mock.Mock()
        register.require_grant = mock.Mock()
        gate = done_ask.DoneGate(ledger, Adapter(), register,
                                 writer=mock.Mock(), owner_account="owner")
        gate._after = mock.Mock()
        with mock.patch.object(done_ask.owner_lines, "acts_in",
                               return_value=[mock.Mock(kind="DONE",
                                                       ticket="TIKE-1")]), \
                mock.patch.object(done_ask.owner_lines, "done_for",
                                  return_value=mock.Mock()), \
                mock.patch.object(ask, "stores_for", return_value={}), \
                mock.patch.object(ask, "record_answer",
                                  side_effect=lambda stores, **kw: recorded.append(kw)):
            gate._answer("TIKE-1", "github:comment:17", "a" * 64)
        self.assertEqual(recorded[0]["subject"], "TIKE-1")


if __name__ == "__main__":
    unittest.main()
