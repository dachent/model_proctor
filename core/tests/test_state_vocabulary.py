#!/usr/bin/env python3
"""The state vocabulary is a closed list with typed transitions (LED-1, R6/R10).

A board that accepts any string is not a control: LED-1 requires one vocabulary
carrying the #121 mission and ticket states, every change as a compare-and-swap,
and R10 says "unclassified" and "unverified" are not end states. This suite
pins the vocabulary itself: no dangling transition, no silent extra state, no
word that is not on a list, and a refusal that names the pair it refused.

Run: python -m unittest discover -s core/tests -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import state_schema as schema  # noqa: E402


class VocabularyShapeTest(unittest.TestCase):
    def test_every_vocabulary_is_a_unique_non_empty_tuple(self):
        self.assertTrue(schema.VOCABULARIES)
        for name, words in schema.VOCABULARIES.items():
            with self.subTest(vocabulary=name):
                self.assertIsInstance(words, tuple)
                self.assertTrue(words, f"{name} is empty")
                self.assertEqual(len(words), len(set(words)), f"{name} repeats a word")
                for word in words:
                    self.assertIsInstance(word, str)
                    self.assertTrue(word.strip(), f"{name} holds a blank word")
                    self.assertEqual(word, word.strip())

    def test_the_transition_tables_cover_their_vocabulary_exactly(self):
        self.assertEqual(set(schema.TRANSITIONS), set(schema.TRANSITION_KINDS))
        for kind in schema.TRANSITION_KINDS:
            with self.subTest(kind=kind):
                states = schema.states(kind)
                table = schema.TRANSITIONS[kind]
                self.assertEqual(set(table), set(states),
                                 f"{kind}: the table and the vocabulary differ")

    def test_no_transition_points_outside_the_vocabulary(self):
        for kind in schema.TRANSITION_KINDS:
            states = set(schema.states(kind))
            for source, targets in schema.TRANSITIONS[kind].items():
                with self.subTest(kind=kind, source=source):
                    self.assertIsInstance(targets, tuple)
                    for target in targets:
                        self.assertIn(target, states)
                        self.assertNotEqual(target, source,
                                            "a same-state edit is not a transition entry")

    def test_terminal_states_have_no_exit(self):
        for kind, terminal in schema.TERMINAL.items():
            with self.subTest(kind=kind):
                for state in terminal:
                    self.assertIn(state, schema.states(kind))
                    self.assertEqual(schema.TRANSITIONS[kind][state], (),
                                     f"{kind}: {state} is terminal and has an exit")

    def test_the_mission_vocabulary_carries_the_121_states(self):
        for word in ("CREATED", "ACTIVE", "PAUSED", "BLOCKED", "CANCELLED",
                     "COMPLETE"):
            self.assertIn(word, schema.MISSION_STATES)

    def test_the_ticket_vocabulary_carries_the_plan_and_delivery_states(self):
        for word in ("CODING", "VERIFY", "REVIEW", "INTEGRATE", "DONE"):
            self.assertIn(word, schema.TICKET_STATES)
        plan_states = [w for w in schema.TICKET_STATES if w.startswith("PLAN_")]
        self.assertTrue(plan_states, "no PLAN_* state")
        self.assertEqual(set(schema.TICKET_TERMINAL), {"DONE"})

    def test_the_plan_names_no_cancelled_ticket_state(self):
        """4.3 names PLAN_*, CODING, VERIFY, REVIEW, INTEGRATE, DONE — and no
        cancelled or dropped state; S2.md says so, and DONE is the one exit."""
        self.assertNotIn("CANCELLED", schema.TICKET_STATES)
        self.assertNotIn("DROPPED", schema.TICKET_STATES)
        self.assertEqual(schema.TRANSITIONS["ticket"]["DONE"], ())

    def test_a_draft_plan_cannot_skip_the_published_state(self):
        """PLN-3: never code an unpublished plan, so no draft-to-verified edge."""
        self.assertFalse(schema.transition_allowed("ticket", "PLAN_DRAFT",
                                                   "PLAN_VERIFIED"))
        self.assertTrue(schema.transition_allowed("ticket", "PLAN_DRAFT",
                                                  "PLAN_PUBLISHED"))
        self.assertTrue(schema.transition_allowed("ticket", "PLAN_PUBLISHED",
                                                  "PLAN_VERIFIED"))


class TransitionRefusalTest(unittest.TestCase):
    def test_a_listed_transition_is_allowed(self):
        self.assertTrue(schema.transition_allowed("ticket", "CODING", "VERIFY"))
        self.assertTrue(schema.transition_allowed("mission", "ACTIVE", "COMPLETE"))
        self.assertIsNone(schema.check_transition("ticket", "CODING", "VERIFY"))

    def test_a_same_state_edit_is_a_cas_not_a_transition(self):
        for kind in schema.TRANSITION_KINDS:
            state = schema.states(kind)[0]
            with self.subTest(kind=kind):
                self.assertTrue(schema.transition_allowed(kind, state, state))
                self.assertIsNone(schema.check_transition(kind, state, state))

    def test_an_unlisted_state_is_refused_naming_the_state(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("ticket", "CODING", "MERGED")
        self.assertEqual(caught.exception.code, "unknown_state")
        self.assertEqual(caught.exception.to_state, "MERGED")

    def test_an_unlisted_source_state_is_refused(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("mission", "RUNNING", "ACTIVE")
        self.assertEqual(caught.exception.code, "unknown_state")
        self.assertEqual(caught.exception.from_state, "RUNNING")

    def test_an_illegal_transition_is_refused_naming_the_pair(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("ticket", "DONE", "CODING")
        self.assertEqual(caught.exception.code, "illegal_transition")
        self.assertEqual((caught.exception.from_state, caught.exception.to_state),
                         ("DONE", "CODING"))

    def test_unclassified_and_unverified_are_not_end_states(self):
        """R10: they are not states at all, so no board can rest on one."""
        all_words = {word for words in schema.VOCABULARIES.values() for word in words}
        for word in ("unclassified", "unverified", "UNCLASSIFIED", "UNVERIFIED"):
            self.assertNotIn(word, all_words)
        for kind in schema.TRANSITION_KINDS:
            with self.assertRaises(schema.StateRefused) as caught:
                schema.check_transition(kind, schema.states(kind)[0], "unclassified")
            self.assertEqual(caught.exception.code, "unknown_state")

    def test_an_unknown_transition_kind_is_loud(self):
        with self.assertRaises(KeyError):
            schema.states("widget")

    def test_a_refusal_is_a_typed_error_with_the_kind_and_the_pair(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("ticket", "VERIFY", "INTEGRATE")
        refusal = caught.exception
        self.assertEqual(refusal.kind, "ticket")
        self.assertIn("VERIFY", str(refusal))
        self.assertIn("INTEGRATE", str(refusal))


class CasRuleTest(unittest.TestCase):
    def test_a_ledger_change_kind_declares_a_revision_cas(self):
        """LED-1: every change, same-state edits included, is a CAS."""
        for kind in ("mission", "ticket", "run", "attempt"):
            self.assertIn(kind, schema.CAS_KINDS)
        self.assertTrue(set(schema.CAS_KINDS) <= set(schema.TRANSITION_KINDS))

    def test_every_lifecycle_is_cas_or_guarded_by_a_named_rule(self):
        for kind in schema.TRANSITION_KINDS:
            with self.subTest(kind=kind):
                self.assertTrue(kind in schema.CAS_KINDS
                                or kind in schema.GUARDED_WITHOUT_CAS,
                                f"{kind} has neither a CAS nor a named guard")
        self.assertEqual(set(schema.GUARDED_WITHOUT_CAS),
                         {"remote_write", "lease", "grant", "hold", "plan"})

    def test_the_lease_grant_hold_and_plan_tables_are_closed(self):
        for kind in ("lease", "grant", "hold", "plan"):
            with self.subTest(kind=kind):
                self.assertIn(kind, schema.TRANSITION_KINDS)
                self.assertEqual(set(schema.TRANSITIONS[kind]),
                                 set(schema.VOCABULARIES[kind]))

    def test_an_expired_lease_keeps_its_scope_until_reclaimed(self):
        self.assertTrue(schema.transition_allowed("lease", "held", "expired"))
        self.assertTrue(schema.transition_allowed("lease", "expired",
                                                  "reclaimed"))
        self.assertFalse(schema.transition_allowed("lease", "reclaimed", "held"))

    def test_a_relay_grant_is_never_active_in_the_vocabulary(self):
        """The state list holds them apart; the schema's CHECK enforces it."""
        self.assertIn("active", schema.GRANT_STATES)
        self.assertIn("OUTCOME_UNKNOWN", schema.GRANT_STATES)
        self.assertTrue(schema.transition_allowed("grant", "active",
                                                  "OUTCOME_UNKNOWN"))

    def test_every_remote_write_kind_the_plan_names_is_listed(self):
        for kind in ("comment", "plan_publish", "pr_open", "pr_merge", "prompt",
                     "approval", "push", "page"):
            self.assertIn(kind, schema.REMOTE_WRITE_KINDS)

    def test_remote_write_lifecycle_is_closed(self):
        """LED-4: an intent, a write, a result — and no path out of it."""
        self.assertEqual(
            schema.check_transition("remote_write", "INTENDED", "WRITTEN"), None)
        self.assertIsNone(
            schema.check_transition("remote_write", "OUTCOME_UNKNOWN", "CONFIRMED"))
        with self.assertRaises(schema.StateRefused):
            schema.check_transition("remote_write", "CONFIRMED", "INTENDED")
        self.assertEqual(schema.TRANSITIONS["remote_write"]["CONFIRMED"], ())


if __name__ == "__main__":
    unittest.main()
