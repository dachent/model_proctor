#!/usr/bin/env python3
"""GOV-5 at the tick: an in-place seat change is detected, recorded and scoped.

Finding 36 (audit-2 row 26): `gov/seats.py`'s switch() had no caller — a control
that existed only in its tests. The plan's clause (GOV-5, R9/R20; 5.1 row 642):
an in-place seat change is **detected and recorded**, refused only where the
seat's configured profile is itself scoped to the recorded model, and a change
with no replayed comparison is recorded `UNPROVEN`.

The product's own evidence at a seat is the ledger's record of the model that ran
and the preflight's answer for the model that will run now; the tick asks for it
on every start. These cases drive the **tick**: a lane starts, the roster moves
(the seat's first leg dies), and the next start under the same seat is the moment
the change is seen.

  * a shared profile: one `switch_detected` record, `UNPROVEN`, and the start is
    not prevented — the same change on a later tick is the same record;
  * a model-scoped profile: one `switch_refused` record and the start is refused
    (the lane is resumed from the ledger); the same change is not recorded twice.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_seat_change.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402

TARGET = gov_kit.TARGET["key"]
LIVE = "fake/one"
FALLBACK = "fake/two"


def table(model_scoped):
    """One seat, two legs: the first is the model that runs, the second its fallback."""
    return {"seats": {"orchestrator": {
        "model_scoped": model_scoped,
        "routes": [{"model": LIVE}, {"model": FALLBACK}]}}}


class Base(GovCase):
    """The machine reads as its lock says, and the table is the one installed."""

    SCOPED = False

    def setUp(self):
        super().setUp()
        import gov
        import preflight
        seen = {name: {"version": one["version"], "sha256": one.get("sha256")}
                for name, one in preflight.load_lock()["components"].items()}
        self.addCleanup(setattr, preflight, "observe_all", preflight.observe_all)
        preflight.observe_all = lambda environ=None: dict(seen)
        self.addCleanup(gov.register, "seats", None)

    def governor_on(self):
        return self.governor(seats=False, seats_table=table(self.SCOPED),
                             roster=[LIVE, FALLBACK],
                             cap=dict(gov_kit.CAP, provider_max_in_flight=1))

    def records(self):
        out = []
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='seat' ORDER BY seq"
        ).fetchall():
            try:
                out.append(json.loads(row["payload"]))
            except ValueError:
                continue
        return out

    def switches(self):
        return [one for one in self.records()
                if str(one.get("state", "")).startswith("switch_")]

    def lose_the_session(self, governor):
        """The lane's session is gone, and the next tick settles its slot.

        A dropped session leaves its slot held until the tick's own settle stage
        frees it; the start after that is the moment the seat is asked again.
        """
        for sid in list(governor.host.fake.sessions):
            governor.host.fake.sessions.pop(sid, None)
        return self.tick(governor)

    def first_start(self, governor):
        report = self.tick(governor)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(started, report.dispatch)
        models = [one for one in self.records()
                  if one.get("state") == "model_recorded"]
        self.assertEqual([one["model"] for one in models], [LIVE], models)
        self.assertEqual(self.switches(), [],
                         "a first start is not a change in place")
        return report

    def moved(self, governor):
        """The roster moves: the seat's first leg is gone, its fallback answers."""
        self.lose_the_session(governor)
        governor.config["roster"] = [FALLBACK]
        return self.tick(governor)


class Shared(Base):
    """A profile that is not model-scoped: detected and recorded, not prevented."""

    SCOPED = False

    def test_the_change_is_recorded_unproven_and_once(self):
        governor = self.governor_on()
        self.first_start(governor)
        report = self.moved(governor)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(started, "a shared profile refused the start: %s"
                        % (report.dispatch,))
        switches = self.switches()
        self.assertEqual(len(switches), 1, switches)
        one = switches[0]
        self.assertEqual(one["state"], "switch_detected", one)
        self.assertFalse(one["refused"], one)
        self.assertEqual((one["expected"], one["observed"]), (LIVE, FALLBACK), one)
        self.assertEqual(one["profile_scope"], "shared", one)
        self.assertEqual(one["verdict"], "UNPROVEN", one)
        self.assertEqual(one["replay"], "none", one)
        # the same change on the next tick is the same record
        self.lose_the_session(governor)
        self.tick(governor)
        self.assertEqual(len(self.switches()), 1, self.switches())

    def test_a_start_with_no_change_records_no_switch(self):
        governor = self.governor_on()
        self.first_start(governor)
        self.lose_the_session(governor)
        report = self.tick(governor)
        self.assertTrue([one for one in report.dispatch.get("started") or ()
                         if one.get("target") == TARGET], report.dispatch)
        self.assertEqual(self.switches(), [], self.switches())


class ModelScoped(Base):
    """The seat's profile is scoped to its recorded model: the change is refused."""

    SCOPED = True

    def test_the_same_change_recorded_twice_is_one_row(self):
        """The dedupe itself: `record_change` twice with the same refused change.

        A refused change leaves the recorded model standing, so the next start
        asks again and `record_change` sees the same change again; by hand here:
        the second call returns the record and writes no second row, and the
        dedupe (`_same_change`) switched off reds it. The tick's own path never
        reaches it twice for one change, which is why the "once" the test's name
        claims had no node of its own.
        """
        import seats
        governor = self.governor_on()
        self.first_start(governor)
        conn = governor.store().connection()
        store = governor.store()
        seat = seats.Table.from_config(table(self.SCOPED)).seat("orchestrator")
        first = seats.record_change(conn, store, governor, "orchestrator",
                                    seat, FALLBACK)
        self.assertIsNotNone(first, first)
        self.assertEqual(first["state"], "switch_refused", first)
        rows = len(self.switches())
        again = seats.record_change(conn, store, governor, "orchestrator",
                                    seat, FALLBACK)
        self.assertEqual(len(self.switches()), rows,
                         "the same change was written a second time")
        self.assertEqual(again["state"], "switch_refused", again)
        self.assertEqual(again["verdict"], "UNPROVEN", again)

    def test_the_change_is_refused_and_recorded_once(self):
        governor = self.governor_on()
        self.first_start(governor)
        report = self.moved(governor)
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(refused, report.dispatch)
        self.assertEqual(refused[0].get("code"), ifc.POLICY_REFUSED, refused)
        self.assertIn("model-scoped", str(refused[0]), refused)
        self.assertEqual(report.dispatch.get("started"), [], report.dispatch)
        switches = self.switches()
        self.assertEqual(len(switches), 1, switches)
        one = switches[0]
        self.assertEqual(one["state"], "switch_refused", one)
        self.assertTrue(one["refused"], one)
        self.assertEqual((one["expected"], one["observed"]), (LIVE, FALLBACK), one)
        self.assertEqual(one["profile_scope"], "model_scoped", one)
        self.assertEqual(one["verdict"], "UNPROVEN", one)
        # the change stands: the next start is refused again, with no second record
        self.lose_the_session(governor)
        again = self.tick(governor)
        self.assertEqual(again.dispatch.get("started"), [], again.dispatch)
        self.assertTrue([one for one in again.dispatch.get("refused") or ()
                         if one.get("target") == TARGET], again.dispatch)
        self.assertEqual(len(self.switches()), 1, self.switches())

    def test_a_model_recorded_once_is_not_a_change(self):
        governor = self.governor_on()
        self.first_start(governor)
        self.lose_the_session(governor)
        self.tick(governor)
        self.assertEqual(self.switches(), [], self.switches())


if __name__ == "__main__":
    unittest.main()
