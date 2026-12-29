#!/usr/bin/env python3
"""gov/seats.py: the seat table and every leg preflighted (S7a P5).

AC6 (the orchestrator seat with a dead leg or no recorded model fails),
AC7 (an inherited token is cleared before the seat's profile is read),
AC8 (an in-place switch is detected and recorded; refused only under a
model-scoped profile), AC9 (a change without a replay is recorded UNPROVEN),
table 5 row 616 (a dead route fails preflight) and 5.1 row 642 (a dead leg, a
stale token, a switch and an unproven change are four distinct outcomes).

Each case's docstring says what makes it red without the code it guards. No test
reads a live provider, a real roster or this machine's catalog: the model list,
the profile and the wire are fixtures.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_seats.py" -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import seats  # noqa: E402

TOKEN = "EXAMPLE_TOKEN"
LIVE = "fireworks/model-a"
DEAD = "fireworks/retired-model"
FALLBACK = "openrouter/model-b"

#: The seat table: the orchestrator (which GOV-5 covers as well as the workers)
#: and one worker seat. Every leg names the environment variable its provider
#: reads -- a name, never a value.
CONFIG = {
    "seats": {
        "orchestrator": {
            "model_scoped": True,
            "routes": [{"model": LIVE, "credential_env": TOKEN},
                       {"model": FALLBACK, "credential_env": TOKEN}],
        },
        "substantial": {
            "model_scoped": False,
            "routes": [{"model": LIVE, "credential_env": TOKEN}],
        },
    }
}
MODELS = (LIVE, FALLBACK)


def table(config=None):
    return seats.Table.from_config(config or CONFIG)


LOCK = {"schema": "bvh.versions/v1", "components": {
    "kimi_code": {"version": "2.10.2", "licence": "proprietary"},
    "superpowers": {"version": "7.0.1", "licence": "MIT"},
    "gitleaks": {"version": "8.28.0", "licence": "MIT", "sha256": "a" * 64},
    "python": {"version": "3.10", "licence": "PSF-2.0"}}}
OBSERVED = {"kimi_code": {"version": "2.10.2"},
            "superpowers": {"version": "7.0.1"},
            "gitleaks": {"version": "8.28.0", "sha256": "a" * 64},
            "python": {"version": "3.10.5"}}


def no_token_read(environ):
    """A profile reader that refuses to be handed an inherited token.

    Half of AC7's evidence: if the preflight reads the profile before clearing,
    this is what the leg would have authenticated with.
    """
    if TOKEN in environ:
        raise AssertionError("the profile was read while %s was still inherited"
                             % (TOKEN,))
    return {"seat": "orchestrator", "model_scoped": True, "inject": [TOKEN],
            "served": [TOKEN]}


class Orchestrator(GovCase):
    """AC6 and row 616: a dead leg, a dead route, and the recorded model."""

    def test_a_dead_leg_or_an_unrecorded_model_fails(self):
        """Red when preflight returns ok on a dead leg, or the model is absent
        from the record. A configured fallback leg is allowed (GOV-5 R23): the
        record names the model that ran and the leg that was dead."""
        dead_first = {"seats": {"orchestrator": {
            "model_scoped": True,
            "routes": [{"model": DEAD, "credential_env": TOKEN},
                       {"model": LIVE, "credential_env": TOKEN}]}}}
        verdict = seats.preflight("orchestrator", table=table(dead_first),
                                  models=MODELS, lock=LOCK, observed=OBSERVED, environ={},
                                  read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        self.assertTrue(verdict.ok, verdict.record)
        self.assertEqual(verdict.model, LIVE)
        self.assertEqual([row["state"] for row in verdict.record["routes"]],
                         ["dead_leg", "model_recorded"])
        self.assertEqual(verdict.record["model"], LIVE,
                         "the record must name the model that will run")

        # every route dead: the seat does not start
        all_dead = {"seats": {"orchestrator": {
            "model_scoped": True,
            "routes": [{"model": DEAD, "credential_env": TOKEN}]}}}
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(all_dead),
                            models=MODELS, lock=LOCK, observed=OBSERVED, environ={},
                            read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn(DEAD, str(caught.exception))

        # no live catalog supplied: a leg cannot be shown alive, so it is not
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=None, lock=LOCK, observed=OBSERVED,
                            environ={}, read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn("catalog", str(caught.exception))

        # a model that was never recorded is not a recorded model
        verdict = seats.preflight("orchestrator", table=table(), models=MODELS, lock=LOCK, observed=OBSERVED,
                                  environ={},
                                  read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        conn = self.conn
        store = _ledger(conn)
        event_id = seats.write(conn, store, verdict.record, ticket=None)
        row = conn.execute("SELECT payload FROM events WHERE id=?",
                           (event_id,)).fetchone()
        self.assertIsNotNone(row, "the verdict is not in the ledger")
        self.assertEqual(json.loads(row["payload"])["model"], LIVE)
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.write(conn, store, dict(verdict.record, model=None))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_dead_leg_stale_token_switch_and_unproven_are_distinct(self):
        """Row 642: four sentences, four outcomes -- no two share one word.

        Red when any two of the four are recorded as the same state, which is
        how one sentence passes on another package's evidence.
        """
        outcomes = {}

        all_dead = {"seats": {"orchestrator": {
            "model_scoped": True,
            "routes": [{"model": DEAD, "credential_env": TOKEN}]}}}
        try:
            seats.preflight("orchestrator", table=table(all_dead),
                            models=MODELS, lock=LOCK, observed=OBSERVED, environ={},
                            read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        except seats.SeatRefused as exc:
            outcomes["dead_leg"] = seats.outcomes_of(exc.record)
        verdict = seats.preflight("orchestrator", table=table(),
                                  models=MODELS, lock=LOCK, observed=OBSERVED,
                                  environ={TOKEN: "stale"},
                                  read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        outcomes["stale_token"] = seats.outcomes_of(verdict.record)

        wire = self.wire("fireworks/model-other")
        changed = seats.switch("orchestrator", table=table(), expected=LIVE,
                              wire_paths=[wire])
        outcomes["switch"] = seats.outcomes_of(changed)
        unproven = seats.switch("substantial", table=table(), expected=LIVE,
                                wire_paths=[wire])
        outcomes["unproven"] = seats.outcomes_of(unproven)

        self.assertEqual(sorted(outcomes), ["dead_leg", "stale_token",
                                            "switch", "unproven"])
        for left in outcomes:
            for right in outcomes:
                if left >= right:
                    continue
                self.assertFalse(set(outcomes[left]) & set(outcomes[right]),
                                 "%s and %s share an outcome: %r"
                                 % (left, right, outcomes))

    def wire(self, model, alias=None, at=1795400000000):
        """One invented wire: the extractor's shape, one model per turn."""
        path = Path(self.roots.tmp) / ("wire-%d.jsonl" % (at,))
        rows = [
            {"protocol_version": "1.4", "time": at, "type": "metadata"},
            {"time": at + 10, "type": "llm.request", "model": model,
             "modelAlias": alias or model, "provider": "example",
             "agentId": "main"},
        ]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                        encoding="utf-8")
        return path


class Token(GovCase):
    """AC7: the inherited token is cleared before the profile is read."""

    def test_a_stale_inherited_token_is_cleared_first(self):
        """Red when the leg reads an inherited value, or the clearing lands
        after the read: `no_token_read` raises on the swapped order."""
        environ = {TOKEN: "a-stale-inherited-value", "SystemRoot": "C:/Windows"}
        verdict = seats.preflight("orchestrator", table=table(), models=MODELS, lock=LOCK, observed=OBSERVED,
                                  environ=environ, read_profile=no_token_read)
        self.assertTrue(verdict.ok, verdict.record)
        self.assertEqual(verdict.record["cleared"], [TOKEN])
        self.assertEqual(list(verdict.record["order"]),
                         ["clear_inherited", "profile", "legs"])
        self.assertNotIn("a-stale-inherited-value", json.dumps(verdict.record),
                         "the inherited value reached the record")


class Route(GovCase):
    """Row 616 #47: a dead route fails preflight; its twin passes."""

    def test_a_dead_route_fails_preflight(self):
        """Red when the preflight is ok on a dead leg."""
        dead = {"seats": {"orchestrator": {
            "model_scoped": True,
            "routes": [{"model": DEAD, "credential_env": TOKEN}]}}}
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(dead), models=MODELS, lock=LOCK, observed=OBSERVED,
                            environ={},
                            read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertTrue(caught.exception.record["refused"],
                        caught.exception.record)
        twin = seats.preflight("orchestrator", table=table(), models=MODELS, lock=LOCK, observed=OBSERVED,
                               environ={},
                               read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]})
        self.assertTrue(twin.ok, twin.record)


class Switch(GovCase):
    """AC8 and AC9: detected and recorded, scoped, and UNPROVEN without replay."""

    def test_an_in_place_switch_is_detected_and_scoped(self):
        """Red when there is no record, or a refusal is claimed under a profile
        that is not model-scoped."""
        wire = Orchestrator.wire(self, "fireworks/model-other")
        recorded = seats.switch("orchestrator", table=table(), expected=LIVE,
                                wire_paths=[wire], at=seats._stamp())
        self.assertEqual(recorded["state"], "switch_refused", recorded)
        self.assertTrue(recorded["refused"])
        self.assertEqual(recorded["profile_scope"], "model_scoped")
        self.assertEqual(recorded["observed"], "fireworks/model-other")

        shared = seats.switch("substantial", table=table(), expected=LIVE,
                              wire_paths=[wire], at=seats._stamp())
        self.assertEqual(shared["state"], "switch_detected", shared)
        self.assertFalse(shared["refused"],
                         "a refusal was claimed under a profile that is not "
                         "model-scoped")
        self.assertEqual(shared["profile_scope"], "shared")

        conn = self.conn
        store = _ledger(conn)
        for record in (recorded, shared):
            seats.write(conn, store, record)
        rows = conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='seat' ORDER BY seq").fetchall()
        self.assertEqual(len(rows), 2, "a switch that was detected is recorded")
        self.assertEqual(json.loads(rows[0]["payload"])["state"],
                         "switch_refused")
        self.assertEqual(json.loads(rows[1]["payload"])["state"],
                         "switch_detected")

    def test_a_wire_that_names_no_model_is_refused(self):
        """Q2: red when the guard is removed and a switch is decided from a wire
        with no model at all -- an absent reading is not "unchanged"."""
        wire = Orchestrator.wire(self, "fireworks/model-other", at=1795400020000)
        wire.write_text(json.dumps({"protocol_version": "1.4",
                                    "time": 1795400020000,
                                    "type": "metadata"}) + chr(10),
                        encoding="utf-8")
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.switch("orchestrator", table=table(), expected=LIVE,
                         wire_paths=[wire])
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn("names no model", str(caught.exception))

    def test_a_change_without_replay_is_unproven(self):
        """Red when a change with no replayed comparison is recorded as
        anything but UNPROVEN (GOV-5: a change is justified by a replay or
        recorded UNPROVEN)."""
        wire = Orchestrator.wire(self, "fireworks/model-other", at=1795400010000)
        record = seats.switch("substantial", table=table(), expected=LIVE,
                              wire_paths=[wire])
        self.assertEqual(record["verdict"], seats.UNPROVEN, record)
        self.assertEqual(record["replay"], "none")
        with_replay = seats.switch("substantial", table=table(), expected=LIVE,
                                   wire_paths=[wire],
                                   replay={"verdict": "same"})
        self.assertEqual(with_replay["verdict"], seats.REPLAYED)
        self.assertEqual(with_replay["replay"]["verdict"], "same")


class Normal(GovCase):
    """The ordinary way: a real store, a real ledger, the seam P2 asks for."""

    def test_the_ordinary_way_and_the_seam(self):
        conn = self.conn
        store = _ledger(conn)
        governor = _Governor(conn, store, seats._stamp)
        bound = seats.install(table(), governor=governor, models=MODELS, lock=LOCK, observed=OBSERVED,
                              environ={},
                              read_profile=lambda env: {"inject": [TOKEN],
                                                        "served": [TOKEN]})
        verdict = bound(models=MODELS, ticket="PROJ-1")
        self.assertTrue(verdict["ok"], verdict["record"])
        row = conn.execute("SELECT payload FROM events WHERE entity_type='seat'"
                          ).fetchone()
        self.assertIsNotNone(row, "the seam recorded nothing")
        self.assertEqual(json.loads(row["payload"])["model"], LIVE)
        self.assertEqual(gov_hooks()["seats"], bound,
                         "the seam P2's dispatch asks for is not registered")


class _Governor:
    """The three attributes the seam uses; a stub, so no tick runs here."""

    def __init__(self, conn, ledger, clock):
        self._conn = conn
        self._ledger = ledger
        self._clock = clock

    def _store(self):
        return self._ledger

    def now(self):
        return self._clock()

    def connection(self):
        return self._conn


class AsItShips(GovCase):
    """The seam called the way the dispatch will: a real governor, default clock."""

    def test_the_seam_through_the_real_governor(self):
        """Red when the seam needs an injected clock or a stand-in governor: the
        record's time comes from the governor's own clock (zoned UTC)."""
        governor = self.governor()
        bound = seats.install(table(), governor=governor, models=MODELS,
                              lock=LOCK, observed=OBSERVED, environ={},
                              read_profile=lambda env: {"inject": [TOKEN],
                                                        "served": [TOKEN]})
        verdict = bound(models=MODELS, ticket="PROJ-1")
        self.assertTrue(verdict["ok"], verdict["record"])
        self.assertTrue(verdict["record"]["at"].endswith(("+00:00", "Z")),
                        verdict["record"]["at"])
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='seat'").fetchone()
        self.assertEqual(json.loads(row["payload"])["model"], LIVE)
        self.assertEqual(gov_hooks()["seats"], bound)


class Refused(GovCase):
    """Rulings 8, 9, 10, 11: recorded, paged once, scoped, and never blind."""

    def profile(self, served=(TOKEN,)):
        return lambda env: {"inject": [TOKEN], "served": list(served)}

    def test_two_dispatches_in_one_second_both_record(self):
        """Ruling 8: the event id carries the ticket and the attempt, so a second
        dispatch for one seat in the same second is another row, not a crash."""
        governor = self.governor()
        bound = seats.install(table(), governor=governor, models=MODELS,
                              environ={}, lock=LOCK, observed=OBSERVED,
                              read_profile=self.profile())
        first = bound(models=MODELS, ticket="PROJ-1")
        second = bound(models=MODELS, ticket="PROJ-2")
        self.assertTrue(first["ok"] and second["ok"])
        rows = self.conn.execute(
            "SELECT * FROM events WHERE entity_type='seat' ORDER BY seq"
        ).fetchall()
        self.assertEqual(len(rows), 2, [row["id"] for row in rows])
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])

    def test_a_refusal_is_recorded_and_paged_once(self):
        """Ruling 9: a refused seat leaves a row and one page, not silence."""
        governor = self.governor()
        bound = seats.install(table(), governor=governor, models=MODELS,
                              environ={}, lock=LOCK, observed=OBSERVED,
                              read_profile=self.profile(served=()))
        with self.assertRaises(seats.SeatRefused):
            bound(models=MODELS, ticket="PROJ-1")
        rows = self.conn.execute(
            "SELECT * FROM events WHERE entity_type='seat'").fetchall()
        self.assertEqual(len(rows), 1, rows)
        payload = json.loads(rows[0]["payload"])
        self.assertEqual(payload["state"], "refused")
        self.assertEqual(payload["page"]["state"], "delivered", payload["page"])
        ticket = governor.page_ticket
        comments = governor._raw_tracker.read_comments(ticket)
        self.assertEqual(len(comments), 1, comments)
        with self.assertRaises(seats.SeatRefused):
            bound(models=MODELS, ticket="PROJ-1")
        self.assertEqual(len(governor._raw_tracker.read_comments(ticket)), 1,
                         "a repeat of the same refusal pages a second comment")

    def test_another_component_out_of_step_is_not_the_host_moving_on(self):
        """Ruling 10: only the host's version earns that page and the void
        receipt; a gitleaks difference gets its own text."""
        lock = json.loads(json.dumps(LOCK))
        lock["components"]["gitleaks"]["sha256"] = "b" * 64
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={}, read_profile=self.profile(),
                            lock=lock, observed=OBSERVED)
        page = caught.exception.record["page"]
        self.assertEqual(page["reason"], "host_lock_mismatch", page)
        self.assertNotIn("moved on", page["body"])
        self.assertNotIn("receipt is void", page["body"])

    def test_a_host_that_cannot_be_read_has_not_moved_on(self):
        """Red when a closed host app is paged as a new version, or the page
        carries the reading's own words (they name a path of the machine)."""
        observed = json.loads(json.dumps(OBSERVED))
        observed["kimi_code"] = {"error": "no host instance under C:/someone"}
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={}, read_profile=self.profile(),
                            lock=LOCK, observed=observed)
        page = caught.exception.record["page"]
        self.assertEqual(page["reason"], "host_version_unreadable", page)
        self.assertNotIn("moved on", page["body"])
        self.assertNotIn("someone", page["body"] + page["key"])

    def test_an_empty_live_roster_is_refused_not_the_installed_one(self):
        """Q1: red when an empty list falls back to the roster given at install:
        a seat would count as alive on a list the catalog no longer carries."""
        governor = self.governor()
        bound = seats.install(table(), governor=governor, models=MODELS,
                              environ={}, lock=LOCK, observed=OBSERVED,
                              read_profile=self.profile())
        with self.assertRaises(seats.SeatRefused) as caught:
            bound(models=[], ticket="PROJ-1")
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn("catalog", str(caught.exception))
        rows = self.conn.execute(
            "SELECT * FROM events WHERE entity_type='seat'").fetchall()
        self.assertEqual(len(rows), 1, "the refusal was not recorded")
        payload = json.loads(rows[0]["payload"])
        self.assertEqual(payload["state"], "refused")
        self.assertTrue(payload["page"].get("state"), payload["page"])
        # an absent roster still falls back to the one given at install
        verdict = bound(models=None, ticket="PROJ-2")
        self.assertTrue(verdict["ok"], verdict)

    def test_no_lock_and_no_served_credential_are_both_refused(self):
        """Ruling 11: a seat is not run against a host nobody checked, and a leg
        whose credential nobody served in this run is not alive."""
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={}, read_profile=self.profile())
        self.assertIn("lock", str(caught.exception))
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={}, read_profile=self.profile(served=()),
                            lock=LOCK, observed=OBSERVED)
        self.assertEqual(caught.exception.record["outcomes"], ["dead_leg"])
        self.assertIn("served", caught.exception.record["routes"][0]["why"])


class HostMoved(GovCase):
    """A host that moved on by itself: refused, both versions named, one page key."""

    def lock(self, kimi="2.10.1"):
        return {"schema": "bvh.versions/v1", "components": {
            "kimi_code": {"version": kimi, "licence": "proprietary"},
            "superpowers": {"version": "7.0.1", "licence": "MIT"},
            "gitleaks": {"version": "8.28.0", "licence": "MIT",
                         "sha256": "a" * 64},
            "python": {"version": "3.10", "licence": "PSF-2.0"}}}

    def observed(self, kimi="2.10.2"):
        return {"kimi_code": {"version": kimi},
                "superpowers": {"version": "7.0.1"},
                "gitleaks": {"version": "8.28.0", "sha256": "a" * 64},
                "python": {"version": "3.10.5"}}

    def test_a_host_that_moved_on_is_refused_named_and_paged_once(self):
        """Red when a newer host is accepted by itself, or the refusal names one
        version only, or every tick would page again (the key is the pair)."""
        with self.assertRaises(seats.SeatRefused) as caught:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={},
                            read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]},
                            lock=self.lock(), observed=self.observed())
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertIn("2.10.1", str(caught.exception))
        self.assertIn("2.10.2", str(caught.exception))
        page = caught.exception.record["page"]
        self.assertEqual(page["reason"], "host_capability_moved")
        self.assertEqual(page["locked"], "2.10.1")
        self.assertEqual(page["observed"], "2.10.2")
        self.assertTrue(page["once"])
        self.assertEqual(page["key"], "bvh:host-capability-2.10.1-2.10.2",
                         "the key is the pair, so a second tick pages once more")
        with self.assertRaises(seats.SeatRefused) as again:
            seats.preflight("orchestrator", table=table(), models=MODELS,
                            environ={},
                            read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]},
                            lock=self.lock(), observed=self.observed())
        self.assertEqual(again.exception.record["page"]["key"], page["key"])

        twin = seats.preflight("orchestrator", table=table(), models=MODELS,
                               environ={},
                               read_profile=lambda env: {"inject": [TOKEN], "served": [TOKEN]},
                               lock=self.lock("2.10.2"),
                               observed=self.observed("2.10.2"))
        self.assertTrue(twin.ok, twin.record)
        self.assertIsNone(twin.record["page"])


class Shapes(GovCase):
    """One typed refusal per wrong shape, never a traceback."""

    def test_every_wrong_shape_is_one_typed_refusal(self):
        """Red when a wrong shape is a TypeError, a KeyError or a silent default."""
        cases = {
            "a table that is a list": lambda: seats.Table.from_config([]),
            "a table with no seats": lambda: seats.Table.from_config({}),
            "a seat that is a string": lambda: seats.Table.from_config(
                {"seats": {"orchestrator": "fireworks/model-a"}}),
            "a route chain that is empty": lambda: seats.Table.from_config(
                {"seats": {"orchestrator": {"routes": []}}}),
            "a number for the scope": lambda: seats.Table.from_config(
                {"seats": {"orchestrator": {"model_scoped": 1,
                                            "routes": [{"model": LIVE}]}}}),
            "a model that is a number": lambda: seats.Table.from_config(
                {"seats": {"orchestrator": {"routes": [{"model": 7}]}}}),
            "no orchestrator seat": lambda: seats.Table.from_config(
                {"seats": {"worker": {"routes": [{"model": LIVE}]}}}),
            "an unknown seat key": lambda: seats.Table.from_config(
                {"seats": {"orchestrator": {"routes": [{"model": LIVE}],
                                            "owner": "me"}}}),
            "no seat at all": lambda: table().seat("absent"),
            "a switch with a number": lambda: seats.switch(
                "orchestrator", table=table(), expected=7, wire_paths=["x"]),
            "no wire": lambda: seats.switch("orchestrator", table=table(),
                                            expected=LIVE, wire_paths=[]),
            "a string for the wires": lambda: seats.switch(
                "orchestrator", table=table(), expected=LIVE,
                wire_paths="one-wire.jsonl"),
            "a record that is not an object": lambda: seats.write(
                None, None, "not a record"),
        }
        for label, call in cases.items():
            with self.assertRaises(seats.SeatRefused, msg=label) as caught:
                call()
            self.assertTrue(caught.exception.code, label)


def _ledger(conn):
    import ledger as ledger_module
    return ledger_module.Ledger(conn=conn)


def gov_hooks():
    import gov
    return gov.HOOKS


if __name__ == "__main__":
    unittest.main()
