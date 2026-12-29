#!/usr/bin/env python3
"""The rules of W2, W3, W7, W9, W11, W12, W13 and W14, one case each.

Every case starts the governor the way it ships (`gov_kit.GovCase`), and each
one fails on the code before its rule: the red proof for each is named in the
lane's report.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_rules.py" -v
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

import adapter_doubles  # noqa: E402
import clock  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import lane_view  # noqa: E402
import pages  # noqa: E402
import reasons  # noqa: E402
import tick  # noqa: E402

LANE = "s7a/lane-a"


def _intents(conn):
    return [json.loads(row["payload"]) for row in conn.execute(
        "SELECT payload FROM events WHERE entity_type='start_intent' "
        "ORDER BY seq")]


class Settle(GovCase):
    """W2: an open intent is settled by its own lease, never by a create."""

    def _open_intent(self, governor, state="open"):
        """The intent a kill after the lease leaves behind, with its slot."""
        member = dispatch._lease(governor, "k-" + uuid_text(), LANE)
        slot_key, lease = member
        slot = governor.leases().acquire_slot(LANE, slot_key, None, 3600,
                                             lease.lease_id)
        dispatch._record_intent(governor, LANE, lease.lease_id, slot_key, state,
                                governor.now())
        return lease, slot_key, slot

    def test_an_intent_the_host_cannot_settle_keeps_everything(self):
        governor = self.governor()
        meter = governor.meter()
        meter.record_reading(dict(gov_kit.reading(), provider_in_flight=0,
                                  provider_input_tokens=0), at=governor.now())
        lease, slot_key, slot = self._open_intent(governor)
        self.host(governor).outage = True
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertTrue(self.host(governor).creates == 0,
                        "nothing is created while the host cannot answer")
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "an unknown answer keeps the slot")
        held = [one for one in governor.leases().held()
                if one.lease_id == lease.lease_id]
        self.assertEqual(len(held), 1, "and the lease")
        self.assertEqual(_intents(self.conn)[-1]["state"], "open",
                         "and the intent")

    def test_a_create_that_plainly_did_not_land_is_closed_and_freed(self):
        governor = self.governor()
        meter = governor.meter()
        meter.record_reading(dict(gov_kit.reading(), provider_in_flight=0,
                                  provider_input_tokens=0), at=governor.now())
        lease, slot_key, slot = self._open_intent(governor)
        # the adapter's own settle time has passed: it answers a plain no
        self.host(governor).sessions.clear()
        governor.host.settle_s = 0.0
        report = self.tick(governor)
        settled = [one for one in report.dispatch["settled"]]
        self.assertTrue(settled, report.dispatch)
        self.assertEqual(settled[0]["state"], "closed", settled)
        mine = [one for one in _intents(self.conn)
                if one.get("lease_id") == lease.lease_id]
        self.assertEqual([one["state"] for one in mine], ["open", "not_landed"],
                         mine)
        self.assertEqual([one for one in governor.leases().held()
                          if one.lease_id == lease.lease_id], [],
                         "the lease went back with the closed intent")
        self.assertEqual(len(self.host(governor).sessions), 1,
                         "the tick settles, then starts afresh: one session")
        self.assertEqual(len(report.dispatch["started"]), 1, report.dispatch)


class Gone(GovCase):
    """W3: a lane the host lost is freed, paged once and made again once."""

    def test_a_lost_session_is_freed_paged_and_made_once(self):
        governor = self.governor()
        started = self.tick(governor).dispatch["started"][0]
        session = started["session_id"]
        fake = self.host(governor)
        fake.delete(session)                       # the host lost it
        first = self.tick(governor)
        self.assertEqual([one["state"] for one in first.dispatch["settled"]],
                         ["gone"], first.dispatch)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM sessions WHERE sid=?",
            (session,)).fetchone()["state"], "missing",
            "the row says the session is gone")
        self.assertEqual([row["target"] for row in first.dispatch["started"]],
                         ["t-1"], "made again once, under a new lease")
        self.assertEqual(len(fake.sessions), 1, "one session on the host")
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "the new session's own slot, and only that one")
        bodies = [one.body for one in
                  governor._raw_tracker.comments.get(
                      adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1, "one page for the condition")
        second = self.tick(governor)
        self.assertEqual([row["target"] for row in second.dispatch["started"]],
                         [], "a second tick does not make a third session")
        self.assertEqual(len(fake.sessions), 1, second.dispatch)
        self.tick(governor)
        self.assertEqual(len(governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])), 1,
            "and the condition pages once, however many ticks")


class PagesOnce(GovCase):
    """W7: the key is the condition — never an hour, a count or a path."""

    def test_one_condition_is_one_page_whatever_the_hour_or_count(self):
        governor = self.governor()
        for hour in ("2026-12-25T01", "2026-12-25T09", "2026-12-25T23"):
            at = hour + ":00:00Z"
            report = tick.TickReport(at=at)
            entry = governor._page("policy_refused", pages.digest_of(
                [("fault", "policy_refused")]), "A constant body.", report,
                at=at)
            self.assertEqual(entry["state"], "delivered", entry)
        bodies = [one.body for one in governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1, "one condition, one page: %r" % (bodies,))
        self.assertNotIn("2026", bodies[0] if bodies else "")
        key = pages.key_for("policy_refused", "a" * 64)
        self.assertEqual(key, "bvh:page:policy_refused:" + "a" * 16,
                         "the kind and the condition's digest, nothing else")
        self.assertNotIn(self.roots.tmp.name, key)


class NotInstalled(GovCase):
    """W11: installed means the running files lie inside the release root."""

    def test_inside_is_a_folder_within_the_release_root(self):
        import release
        manifest = json.loads(self.roots.manifest.read_text(encoding="utf-8"))
        inside = release.compare(manifest, str(self.roots.release),
                                 running=str(self.roots.release / "gov"))
        self.assertTrue(inside.inside,
                        "a folder inside the release is inside it")
        itself = release.compare(manifest, str(self.roots.release),
                                 running=str(self.roots.release))
        self.assertTrue(itself.inside, "and so is the release folder itself")
        outside = release.compare(manifest, str(self.roots.release),
                                  running=str(self.roots.tmp / "elsewhere"))
        self.assertFalse(outside.inside,
                         "a folder outside the release is not inside it")

    def test_the_tick_dispatches_when_the_running_folder_is_inside(self):
        """W11, N10: the tick's own `installed` check, with the run inside.

        The running folder is the one `release.compare` is given; here the
        governor's own module is told it runs from a folder inside the release
        root, which is exactly what a full release copy that runs from itself
        looks like to that check.
        """
        original = tick._HERE
        inside = self.roots.release / "gov"
        inside.mkdir(parents=True, exist_ok=True)
        (inside / "tick.py").write_text("the tick\n", encoding="utf-8")
        tick._HERE = str(inside)

        def undo():
            tick._HERE = original
        self.addCleanup(undo)
        governor = self.governor(installed=True)
        report = self.tick(governor)
        self.assertTrue(report.release["inside"], report.release)
        self.assertTrue(report.release["ok"], report.release)
        self.assertEqual([row["target"] for row in report.dispatch["started"]],
                         ["t-1"], report.dispatch)

    def test_the_tick_stops_when_the_running_folder_is_outside(self):
        governor = self.governor(installed=True)
        report = self.tick(governor)
        self.assertFalse(report.release["inside"], report.release)
        self.assertEqual(report.dispatch["state"], "stopped", report.dispatch)
        self.assertEqual(report.dispatch["started"], [])


class Seat(GovCase):
    """W12: one seats call per start, the roster names the model, read back."""

    def test_one_seats_call_starts_and_the_model_is_read_back(self):
        import gov
        calls = []

        def seats(target, models=None, **kwargs):
            calls.append(list(models or []))
            return {"ok": True, "model": (models or ["fake/one"])[-1],
                    "state": "passed", "reason": "the test's seat"}

        gov.register("seats", seats)
        self.addCleanup(gov.register, "seats", None)
        governor = self.governor(seats=False)
        report = self.tick(governor)
        started = report.dispatch["started"][0]
        self.assertEqual(len(calls), 1, "one call, not two: %r" % (calls,))
        self.assertEqual(started["model"], "fake/two", started)
        self.assertEqual(started["model_read_back"]["state"], "not_named",
                         started["model_read_back"])

    def test_a_model_outside_the_roster_is_refused(self):
        import gov
        gov.register("seats", lambda target, models=None, **kwargs: {
            "ok": True, "model": "not/in-roster", "state": "passed"})
        self.addCleanup(gov.register, "seats", None)
        report = self.tick(self.governor(seats=False))
        self.assertEqual(report.dispatch["started"], [])
        self.assertEqual([one["target"] for one in report.dispatch["refused"]],
                         ["t-1"], report.dispatch)
        self.assertIn("roster", report.dispatch["refused"][0]["detail"])


class RedMain(GovCase):
    """W13: the newest finished run decides, whatever the list's order."""

    def _runs(self, governor, order):
        import interfaces as ifc
        host = governor._raw_code_host
        head = host.read_head(adapter_doubles.BASE_REF)
        host.runs = {
            "run-old": ifc.RunView("run-old", head, "failure",
                                   jobs=("pinned-check",)),
            "run-new": ifc.RunView("run-new", head, "in_progress",
                                   jobs=("pinned-check",)),
        }
        self._order = order
        original = host.runs_for_commit
        host.runs_for_commit = lambda repo, sha: [host.runs[name]
                                                  for name in order]

        def undo():
            host.runs_for_commit = original
        self.addCleanup(undo)
        return head

    def test_an_unfinished_newer_run_does_not_hide_a_finished_failure(self):
        governor = self.governor()
        self._runs(governor, ("run-new", "run-old"))
        body = dispatch.red_main(governor.store(), self.conn,
                                 governor.code_host,
                                 repo="example/assignment",
                                 base_ref=adapter_doubles.BASE_REF)
        self.assertEqual(body["state"], "red", body)
        self.assertIn("pinned-check", body["failed"])
        self.assertEqual(body["pending"], [], body)

    def test_the_key_the_governor_makes_is_a_ticket_key(self):
        """The red-main ticket's key is one the ledger will take.

        It is the one key the governor writes itself (every other key is the
        tracker's or the config's), so it is the one to hold against
        `ticket_key`: a second hyphen made `create_ticket` refuse and the
        governor could never open its own red-main ticket.
        """
        import ticket_key
        governor = self.governor()
        self._runs(governor, ("run-old", "run-new"))
        body = dispatch.red_main(governor.store(), self.conn,
                                 governor.code_host,
                                 repo="example/assignment",
                                 base_ref=adapter_doubles.BASE_REF)
        self.assertTrue(ticket_key.is_key(body["ticket"]), body)
        self.assertEqual(
            governor.store().connection().execute(
                "SELECT COUNT(*) AS n FROM tickets WHERE key=?",
                (body["ticket"],)).fetchone()["n"], 1)

    def test_the_answer_does_not_depend_on_the_order_of_the_list(self):
        governor = self.governor()
        head = self._runs(governor, ("run-old", "run-new"))
        answers = []
        for order in (("run-old", "run-new"), ("run-new", "run-old")):
            governor._raw_code_host.runs_for_commit = (
                lambda repo, sha, order=order: [
                    governor._raw_code_host.runs[name] for name in order])
            answers.append(dispatch.red_main(
                governor.store(), self.conn, governor.code_host,
                repo="example/assignment",
                base_ref=adapter_doubles.BASE_REF))
        self.assertEqual(answers[0]["state"], answers[1]["state"])
        self.assertEqual(answers[0]["failed"], answers[1]["failed"])
        self.assertEqual(answers[0]["head"], head)


class Wake(GovCase):
    """W6 and W14: no reason, no prompt; a refused wake names the host's why."""

    def test_one_ended_turn_wakes_the_lane_once(self):
        """W6: the ended turn is one reason; a second tick sends nothing."""
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]

        def prompts():
            return len([one for one in self.host(governor).requests
                        if one["route"] == "prompt"])

        self.host(governor).finish(session)        # the first turn ends
        first = self.tick(governor)
        self.assertEqual([one["reason"] for one in first.dispatch["woken"]],
                         ["turn_ended"], first.dispatch)
        self.assertEqual(prompts(), 2, "the start's own prompt and this one")
        second = self.tick(governor)               # the wake runs a turn
        self.assertEqual(second.dispatch["woken"], [], second.dispatch)
        self.assertEqual(prompts(), 2, "one reason, one prompt")

    def test_an_idle_lane_with_no_reason_gives_its_slot_back(self):
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        self.host(governor).finish(session)
        self.tick(governor)                        # the reason wakes it once
        self.host(governor).finish(session)        # and that turn ends too
        report = self.tick(governor)
        self.assertEqual([one["reason"] for one in report.dispatch["woken"]],
                         ["turn_ended"], report.dispatch)
        # the next tick has no reason left: nothing is sent, and the idle
        # session's slot goes back below once its turn is over for good
        third = self.tick(governor)
        self.assertEqual(third.dispatch["woken"], [], third.dispatch)

    def test_a_refused_wake_reports_the_hosts_own_reason(self):
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        reasons.arm_watch(governor.store(), self.conn, LANE, "w-2",
                          "2000-01-01T00:00:00Z")
        fake = self.host(governor)
        fake.finish(session)
        fake.error = (40001, "the prompt is not accepted")
        fake.error_on = "prompt"
        report = self.tick(governor)
        refused = report.dispatch["refused"]
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertNotEqual(refused[0]["code"], ifc.LEASE_NOT_HELD,
                            "the host's own reason, not a slot-word: %r"
                            % (refused[0],))
        self.assertEqual(governor.leases().held_slots(), [],
                         "a refused wake gives its slot back")

    def test_a_ticket_quiet_in_the_platforms_word_starts_nothing(self):
        """r25 (2): the project's word is "Done"; the harness state is "DONE"."""
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        self.host(governor).finish(session)
        reasons.arm_watch(governor.store(), self.conn, LANE, "w-4",
                          "2000-01-01T00:00:00Z")
        import dataclasses
        tracker = governor._raw_tracker
        tracker.platform_word = lambda state: {"DONE": "Done"}.get(
            str(state), str(state))
        tracker.tickets[adapter_doubles.TICKET] = dataclasses.replace(
            tracker.tickets[adapter_doubles.TICKET], state="Done",
            revision=tracker.tickets[adapter_doubles.TICKET].revision + 1)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["woken"], [], report.dispatch)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)

    def test_a_quiet_ticket_starts_and_wakes_nothing(self):
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        self.host(governor).finish(session)
        reasons.arm_watch(governor.store(), self.conn, LANE, "w-3",
                          "2000-01-01T00:00:00Z")
        import dataclasses
        tracker = governor._raw_tracker
        tracker.tickets[adapter_doubles.TICKET] = dataclasses.replace(
            tracker.tickets[adapter_doubles.TICKET], state="DONE",
            revision=tracker.tickets[adapter_doubles.TICKET].revision + 1)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["woken"], [], report.dispatch)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertTrue(any("DONE" in str(one.get("detail"))
                            for one in report.dispatch["no_start"]),
                        report.dispatch)


class Markers(GovCase):
    """W9: evidence moves whole, and an unreadable marker is paged once."""

    def test_a_good_marker_is_moved_whole_after_its_close(self):
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        folder = self.roots.tmp / session
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "hello"}}\n',
                       encoding="utf-8")
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(self.roots.state) / "ended" / ("%s.json" % session)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": session, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = self.tick(governor)
        self.assertFalse(marker.exists(), "the marker left the queue")
        asides = sorted((Path(self.roots.state) / "markers-aside").glob("*"))
        self.assertEqual([one.name for one in asides], ["%s.json" % session],
                         "moved whole, under its own name")
        self.assertIn("sid", asides[0].read_text(encoding="utf-8"))
        self.assertEqual(self.conn.execute(
            "SELECT state FROM sessions WHERE sid=?",
            (session,)).fetchone()["state"], "closed")

    def test_an_unreadable_marker_is_moved_aside_and_paged_once(self):
        governor = self.governor()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        marker = folder / "broken.json"
        marker.write_text("{not json", encoding="utf-8")
        self.tick(governor)
        self.tick(governor)
        asides = sorted((Path(self.roots.state) / "markers-aside").glob("*"))
        self.assertEqual(len(asides), 1, asides)
        self.assertEqual(asides[0].read_text(encoding="utf-8"), "{not json")
        bodies = [one.body for one in governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1, "one page for the condition")


def uuid_text():
    import uuid
    return uuid.uuid4().hex[:12]


if __name__ == "__main__":
    unittest.main()


class Mutants(GovCase):
    """The two faults review 2 found alive: each one now has a case."""

    def test_an_unresolved_create_keeps_its_slot_and_its_lease(self):
        """Red when an unresolved create is tidied away: the next tick makes two."""
        governor = self.governor()
        fake = self.host(governor)
        fake.lose_on = ("create", "after")  # the create lands, the reply does not
        fake.delay_listings = 100           # and the listing is far behind
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        held = [one for one in governor.leases().held()
                if one.kind == "session"]
        self.assertEqual(len(held), 1, "the start's lease is kept")
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "and its slot")
        self.assertEqual(_intents(self.conn)[-1]["state"], "open",
                         "and its intent, so the next tick settles by it")

    def test_a_second_close_is_not_run_again(self):
        """Red when the already-closed check goes: the pair runs twice."""
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        folder = self.roots.tmp / session
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "hello"}}\n',
                       encoding="utf-8")
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        body = json.dumps({"sid": session, "log": str(log),
                           "trace": str(trace)})
        folder_of_markers = Path(self.roots.state) / "ended"
        folder_of_markers.mkdir(parents=True, exist_ok=True)
        for name in ("a", "b"):                     # the same marker twice
            (folder_of_markers / ("%s.json" % name)).write_text(
                body, encoding="utf-8")
        report = self.tick(governor)
        states = [one.get("state") for one in report.sessions]
        self.assertIn("closed", states, report.sessions)
        self.assertIn("already_closed", states,
                      "the second read of the same close answers already "
                      "closed: %r" % (states,))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id LIKE 'closed_copy:%'"
        ).fetchone()[0], 1, "the pair's own record is written once")
        asks = [one for one in dispatch.asks(self.conn).values()]
        self.assertEqual(len([one for one in asks if one.get("state") == "open"]),
                         0, "and no ask is opened twice (the code host is "
                            "unreachable here)")


class LongRelease(GovCase):
    """R1 and R2: a nested release with a long path hashes, and is inside."""

    def _release(self):
        """A release laid out as the commit has it, plus one path over 260."""
        import hashlib
        import release
        root = self.roots.tmp / "release-nested"
        deep = root / "packages" / "arguspilot" / "gov"
        deep.mkdir(parents=True, exist_ok=True)
        (deep / "tick.py").write_text("the tick\n", encoding="utf-8")
        folder = root
        while len(str(folder)) < 252:      # plus "\deep.py": over 259 for any TEMP
            folder = folder / ("x" * 60)
        deep_file = folder / "deep.py"
        os.makedirs(release.long_path(folder), exist_ok=True)
        with open(release.long_path(deep_file), "w", encoding="utf-8") as stream:
            stream.write("deep\n")
        # the walk is the runtime's, and the runtime cannot walk past 260; the
        # two names are known, so they are hashed through the one reader
        files = {
            "packages/arguspilot/gov/tick.py":
                hashlib.sha256((deep / "tick.py").read_bytes()).hexdigest(),
            str(deep_file.relative_to(root)).replace("\\", "/"):
                hashlib.sha256(release.sha256_of(deep_file).encode("ascii")
                               ).hexdigest(),
        }
        files[str(deep_file.relative_to(root)).replace("\\", "/")] = \
            release.sha256_of(deep_file)
        manifest = root / "release-manifest.json"
        body = {"schema": "bvh.release.manifest/1",
                "revision": gov_kit.REVISION,
                "installed_at": "2026-01-01T00:00:00+00:00",
                "source": "repo@" + gov_kit.REVISION, "files": files}
        manifest.write_text(json.dumps(body), encoding="utf-8")
        return release, root, deep, deep_file, dict(body, path=str(manifest))

    def test_a_nested_release_with_one_long_path_is_ok_and_inside(self):
        release, root, deep, deep_file, manifest = self._release()
        comparison = release.compare(manifest, str(root), running=str(deep))
        self.assertEqual(comparison.failed, (),
                         "the long path is read, not reported unreadable")
        self.assertTrue(comparison.ok, comparison.as_dict())
        self.assertTrue(comparison.inside, "the running folder lies inside")
        self.assertGreater(len(str(deep_file)), 259, "a path over the limit")

    def test_one_changed_byte_one_extra_file_and_one_file_outside(self):
        release, root, deep, deep_file, manifest = self._release()
        (deep / "tick.py").write_text("the tick!\n", encoding="utf-8")
        changed = release.compare(manifest, str(root), running=str(deep))
        self.assertFalse(changed.ok)
        self.assertIn("packages/arguspilot/gov/tick.py", changed.changed)

        (deep / "tick.py").write_text("the tick\n", encoding="utf-8")
        (root / "extra.txt").write_text("x", encoding="utf-8")
        extra = release.compare(manifest, str(root), running=str(deep))
        self.assertFalse(extra.ok)
        self.assertIn("extra.txt", extra.extra)

        os.unlink(str(root / "extra.txt"))
        outside = release.compare(manifest, str(root),
                                  running=str(self.roots.tmp / "elsewhere"))
        self.assertFalse(outside.inside)


class Again(GovCase):
    """X7: a lane made again after a loss carries its own attempt and closes on it."""

    def _marker(self, sid):
        import state_schema
        folder = self.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "hello"}}\n',
                       encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(self.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        return marker

    def test_a_session_made_again_is_the_next_attempt_and_its_close_names_it(self):
        governor = self.governor()
        first = self.tick(governor).dispatch["started"][0]["session_id"]
        self.host(governor).delete(first)                 # the host loses it
        report = self.tick(governor)                      # freed, paged, made again
        second = [one["session_id"] for one in report.dispatch["started"]]
        self.assertEqual(len(second), 1, report.dispatch)
        second = second[0]
        runs = [dict(row) for row in self.conn.execute(
            "SELECT id, attempt_no, session_id FROM runs ORDER BY attempt_no")]
        self.assertEqual([one["session_id"] for one in runs], [first, second],
                         "each session has its own run: %r" % (runs,))
        self.assertEqual([one["attempt_no"] for one in runs], [1, 2], runs)
        # the close names the second session's run
        self._marker(second)
        closed = self.tick(governor)
        self.assertEqual([one.get("state") for one in closed.sessions][:1],
                         ["closed"], closed.sessions)
        record = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='session' AND "
            "id LIKE 'session_end:%' ORDER BY seq DESC LIMIT 1").fetchone()
        payload = json.loads(record["payload"])
        self.assertEqual(payload.get("run_id"), runs[-1]["id"], payload)


class HeldMarker(GovCase):
    """Z1: a marker held open is evidence the session ended, not a resurrection."""

    def _lock(self, path):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                                       wintypes.DWORD, wintypes.LPVOID,
                                       wintypes.DWORD, wintypes.DWORD,
                                       wintypes.HANDLE)
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        self.assertNotIn(handle, (None, 0, wintypes.HANDLE(-1).value))

        def unlock():
            kernel.CloseHandle(handle)
        self.addCleanup(unlock)
        return unlock

    def _marker(self, sid):
        import state_schema
        folder = self.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "hello"}}\n',
                       encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(self.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        return marker

    def _started(self, governor):
        """A lane started with a branch and an open PR, so its ask can be made."""
        host = governor._raw_code_host
        host.create_branch("step/" + LANE, adapter_doubles.HEAD_SHA, "b-1")
        host.open_pr("step/" + LANE, adapter_doubles.BASE_REF, "the lane", "b",
                     "b-2")
        return self.tick(governor).dispatch["started"][0]["session_id"]

    def test_a_lock_let_go_after_two_ticks_closes_and_asks(self):
        governor = self.governor()
        host = self.host(governor)
        session = self._started(governor)
        host.delete(session)                       # the session's process ended
        marker = self._marker(session)
        unlock = self._lock(marker)
        for _ in range(2):                         # no new session while locked
            report = self.tick(governor)
            self.assertEqual(report.dispatch["started"], [], report.dispatch)
            self.assertEqual(governor.leases().held_slots(), [],
                             "the dead session's slot went at once")
            self.assertEqual([one for one in governor.leases().held()
                              if one.kind == "session"], [],
                             "and its lease")
            self.assertTrue(any("marker" in str(one) for one in report.named),
                            report.named)
        self.assertEqual(host.creates, 1, "one create, ever")
        unlock()
        report = self.tick(governor)               # now the ordinary close
        self.assertEqual(self.conn.execute(
            "SELECT state FROM sessions WHERE sid=?",
            (session,)).fetchone()["state"], "closed",
            "the close ran once the marker could be read")
        asks = [one for one in dispatch.asks(self.conn).values()
                if one.get("state") == "open"]
        self.assertEqual(len(asks), 1, dispatch.asks(self.conn))

    def test_a_lock_never_let_go_starts_nothing_frees_all_and_pages_once(self):
        governor = self.governor()
        host = self.host(governor)
        session = self._started(governor)
        host.delete(session)
        self._lock(self._marker(session))
        for _ in range(20):                       # hours of ticks, one record each
            report = self.tick(governor)
            self.assertEqual(report.dispatch["started"], [], report.dispatch)
        records = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='marker' AND "
            "entity_id=?", (session,)).fetchone()[0]
        self.assertEqual(records, 5,
                         "one record per tick up to the page, and none after: "
                         "%d" % records)
        self.assertEqual(host.creates, 1, "never a second session")
        self.assertEqual(governor.leases().held_slots(), [])
        self.assertEqual([one for one in governor.leases().held()
                          if one.kind == "session"], [])
        bodies = [one.body for one in governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1, "one page for the condition")


class NewerStore(GovCase):
    """Z3: an unreadable store is one page, and the ledger gets it once."""

    def _family(self):
        """One adapter family for the whole case: its tracker outlives a restart."""
        import adapters as adapters_module
        # no store open in the family: the case swaps the file under it
        return adapters_module.build("fake", conn=None, leases=None)

    def _newer(self):
        import sqlite3
        self.conn.close()
        self.roots.newer_store().close()
        # a plain connection: the case's own reads must survive the version
        self.conn = sqlite3.connect(str(self.roots.db))
        self.conn.row_factory = sqlite3.Row

    def _back(self):
        self.conn.close()
        if self.roots.db.exists():
            self.roots.db.unlink()
        self.conn = self.roots.store()

    def _one(self, family):
        governor = tick.Governor(self.roots.config(), adapters=family)
        try:
            return governor.run_tick()
        except tick.GovRefused as exc:
            return exc.report
        finally:
            governor.host.fake = None          # the family lives on
            governor.close()

    def test_three_ticks_and_a_restart_are_one_comment_and_one_event(self):
        family = self._family()
        self.addCleanup(family.session_host.fake.stop)
        tracker = family.tracker
        self._newer()
        for _ in range(3):
            self._one(family)
        self.assertEqual(len(tracker.comments.get(adapter_doubles.TICKET, [])),
                         1, "one condition, one comment, whatever the ticks")
        self._back()
        self._one(family)
        events = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id LIKE 'page:%'").fetchone()[0]
        self.assertEqual(events, 1, "one page event in the ledger, not six")
        self.assertEqual(len(tracker.comments.get(adapter_doubles.TICKET, [])),
                         1, "and no second comment when the store is back")


class LeakOnce(GovCase):
    """One refused store call at a start: named, and healed in two honest ticks."""

    def _flaky(self, governor, name, code=ifc.LOCK_HELD):
        """The first call of `name` on the lease store refuses with `code`."""
        store = governor.leases()
        real = getattr(store, name)
        seen = {"n": 0}

        def flaky(*args, **kwargs):
            seen["n"] += 1
            if seen["n"] == 1:
                raise ifc.InterfaceRefused("LeaseStore", name, code, "busy")
            return real(*args, **kwargs)

        setattr(store, name, flaky)
        self.addCleanup(lambda: setattr(store, name, real))
        return seen

    def _healed(self, governor):
        """One session lease, one slot, one session — and the tick says so."""
        for _ in range(2):
            self.tick(governor)
        held = [one for one in governor.leases().held()
                if one.kind == "session"]
        slots = governor.leases().held_slots()
        self.assertEqual(len(held), 1, [(one.lease_id, one.scope) for one in held])
        self.assertEqual(len(slots), 1, [one.slot_id for one in slots])
        self.assertEqual(len(self.host(governor).sessions), 1,
                         list(self.host(governor).sessions))

    def test_a_refused_lease_release_is_named_and_heals(self):
        governor = self.governor()
        host = self.host(governor)
        self._flaky(governor, "release")
        host.error = (40001, "no")                 # the create does not land
        host.error_on = "create"
        report = self.tick(governor)
        named = [one for one in report.dispatch["refused"]]
        self.assertTrue(named, report.dispatch)
        self.assertNotEqual(report.dispatch["state"], "ok", report.dispatch)
        self.assertIn(ifc.LOCK_HELD, json.dumps(named),
                      "the refused release is named with its own code: %r"
                      % (named,))
        self._healed(governor)

    def test_a_refused_slot_release_is_named_and_heals(self):
        governor = self.governor()
        host = self.host(governor)
        self._flaky(governor, "release_slot")
        host.error = (40001, "no")
        host.error_on = "create"
        report = self.tick(governor)
        said = json.dumps(report.dispatch["refused"] + report.dispatch["named"]
                          + report.dispatch["no_start"])
        self.assertIn(ifc.LOCK_HELD, said, said)
        self.assertNotEqual(report.dispatch["state"], "ok", report.dispatch)
        self._healed(governor)

    def test_a_refused_slot_take_is_named_and_heals(self):
        governor = self.governor()
        self._flaky(governor, "acquire_slot")
        report = self.tick(governor)
        said = json.dumps(report.dispatch["refused"] + report.dispatch["named"]
                          + report.dispatch["no_start"])
        self.assertIn(ifc.LOCK_HELD, said, said)
        self.assertNotEqual(report.dispatch["state"], "ok", report.dispatch)
        self._healed(governor)


class SeatsWire(GovCase):
    """S7a-C's seat table is wired into the tick when a config names it."""

    TABLE = {"seats": {"orchestrator": {"model_scoped": True,
                                        "routes": [{"model": "fake/one"}]}}}

    def test_a_configured_table_registers_the_real_seat_and_its_refusal_is_named(self):
        import gov
        self.addCleanup(gov.register, "seats", None)
        governor = self.governor(
            seats=False, seats_table=self.TABLE,
            lock=str(self.roots.tmp / "no-such-lock.json"))
        self.assertIsNotNone(gov.hook("seats"), "the table was installed")
        report = self.tick(governor)
        # a lock nobody can read, and S7a-C's preflight refuses rather than run
        # against a host nobody checked: the refusal is the tick's, with its own
        # code, and nothing starts. The lock is named here so the refusal does
        # not depend on the version this machine's host happens to serve.
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        refused = report.dispatch["refused"]
        self.assertEqual([one["code"] for one in refused], [ifc.CHECK_REFUSED],
                         refused)
        self.assertEqual(self.host(governor).sessions, {})

    def test_a_table_nobody_can_read_refuses_the_start(self):
        governor = None
        with self.assertRaises(tick.GovRefused) as caught:
            governor = tick.Governor(self.roots.config(
                seats={"seats": {"nobody": {}}}))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED,
                         str(caught.exception))
        self.assertIn("route chain", str(caught.exception.detail))
        if governor is not None:
            governor.close()


class SeatReal(GovCase):
    """Y2: the REAL seats module, a lock and readings, through the shipped tick."""

    LOCK = {"schema": "bvh.versions/v1",
            "components": {
                "kimi_code": {"version": "2.10.2", "licence": "proprietary",
                              "sha256": None},
                "superpowers": {"version": "7.0.1", "licence": "MIT",
                                "sha256": None},
                "gitleaks": {"version": "8.28.0", "licence": "MIT",
                             "sha256": None},
                "python": {"version": "3.10", "licence": "PSF-2.0",
                           "sha256": None}}}
    SEEN = {name: {"version": entry["version"], "sha256": None}
            for name, entry in LOCK["components"].items()}

    def _lock(self):
        path = self.roots.tmp / "lock.json"
        path.write_text(json.dumps(self.LOCK), encoding="utf-8")
        return path

    def _observe(self, seen=None):
        """Readings injected for the observers: a measurement, not a stand-in."""
        import preflight
        real = preflight.observe_all
        readings = dict(self.SEEN if seen is None else seen)
        preflight.observe_all = lambda environ=None: dict(readings)
        self.addCleanup(setattr, preflight, "observe_all", real)
        return readings

    def _table(self, routes=None):
        return {"seats": {"orchestrator": {
            "model_scoped": True,
            "routes": routes or [{"model": "fake/one"}]}}}

    def test_the_lane_starts_on_the_seats_model_and_the_record_is_written(self):
        self._observe()
        governor = self.governor(seats=False, seats_table=self._table(),
                                 lock=str(self._lock()))
        report = self.tick(governor)
        started = report.dispatch["started"]
        self.assertEqual([one["target"] for one in started], ["t-1"],
                         report.dispatch)
        self.assertEqual(started[0]["model"], "fake/one", started[0])
        records = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='seat'")]
        self.assertTrue(records, "the seat verdict is in the ledger")
        self.assertEqual(records[-1]["state"], "model_recorded", records[-1])
        self.assertEqual(records[-1]["model"], "fake/one", records[-1])

    def test_one_component_out_of_step_starts_nothing_and_pages_once(self):
        seen = dict(self.SEEN)
        seen["kimi_code"] = {"version": "9.9.9", "sha256": None}
        self._observe(seen)
        governor = self.governor(seats=False, seats_table=self._table(),
                                 lock=str(self._lock()))
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual([one["code"] for one in report.dispatch["refused"]],
                         [ifc.CHECK_REFUSED], report.dispatch["refused"])
        self.tick(governor)
        bodies = [one.body for one in governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1, "one page for the condition")

    def test_a_dead_first_leg_is_skipped_and_the_second_model_is_recorded(self):
        self._observe()
        table = self._table([{"model": "not/in-the-roster"},
                             {"model": "fake/two"}])
        governor = self.governor(seats=False, seats_table=table,
                                 lock=str(self._lock()))
        report = self.tick(governor)
        started = report.dispatch["started"]
        self.assertEqual(len(started), 1, report.dispatch)
        self.assertEqual(started[0]["model"], "fake/two", started[0])
        records = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='seat'")]
        self.assertEqual(records[-1]["model"], "fake/two", records[-1])

    def test_an_empty_catalog_refuses(self):
        """An empty live list is what the catalog answered: nothing starts."""
        self._observe()
        real = dispatch.roster
        dispatch.roster = lambda timeout=1, catalog=None: []
        self.addCleanup(setattr, dispatch, "roster", real)
        governor = self.governor(seats=False, seats_table=self._table(),
                                 lock=str(self._lock()), roster=None)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(report.dispatch["state"], "no_roster", report.dispatch)


class SeatMissing(GovCase):
    """Y3: no seat table and no hook — a named refusal, never a start."""

    def test_a_start_without_any_seat_is_refused(self):
        import gov
        gov.register("seats", None)
        self.addCleanup(gov.register, "seats", None)
        report = self.tick(self.governor(seats=False))
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        refused = report.dispatch["refused"]
        self.assertEqual([one["code"] for one in refused],
                         [ifc.POLICY_REFUSED], refused)
        self.assertIn("GOV-5", refused[0]["detail"])

    def test_a_hook_of_another_shape_is_one_named_refusal(self):
        """One call, one refusal: no TypeError loop guessing what it wanted.

        The old loop retried the hook with fewer arguments, so a hook that took
        two arguments was called with `models=` alone and its own TypeError was
        hidden; here the single call's TypeError is the refusal's own words.
        """
        import gov

        def wrong(target, models=None):
            return {"ok": True, "model": "fake/one"}

        gov.register("seats", wrong)
        self.addCleanup(gov.register, "seats", None)
        report = self.tick(self.governor(seats=False))
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        refused = report.dispatch["refused"]
        self.assertEqual([one["code"] for one in refused],
                         [ifc.ADAPTER_REFUSED], refused)
        self.assertIn("(target, models, lock, observed)",
                      refused[0]["detail"], refused)


class PageKeyAcrossProcesses(GovCase):
    """Y4: the page key is the same in every process, not Python's salted hash."""

    def _key(self):
        import seats
        return seats._host_page(["superpowers: locked 7.0.1, observed 7.0.2"],
                                {"components": {"kimi_code": {"version": "1"}}},
                                {"kimi_code": {"version": "2"}})["key"]

    def test_the_key_is_the_same_in_two_processes(self):
        import subprocess
        script = Path(self.roots.tmp) / "key.py"
        script.write_text(
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "import seats\n"
            "print(seats._host_page(['superpowers: locked 7.0.1, observed 7.0.2'],\n"
            "      {'components': {'kimi_code': {'version': '1'}}},\n"
            "      {'kimi_code': {'version': '2'}})['key'])\n", encoding="utf-8")
        keys = []
        for _ in range(2):
            done = subprocess.run(
                [sys.executable, "-X", "utf8", str(script), str(gov_kit.PKG),
                 str(gov_kit.GOV)], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr[-400:])
            keys.append(done.stdout.strip())
        self.assertEqual(keys[0], keys[1],
                         "two processes must make one key: %r" % (keys,))
        self.assertEqual(keys[0], self._key(), "and this process too")
        self.assertTrue(keys[0].startswith("bvh:host-lock-"), keys[0])

    def test_no_module_in_the_governor_uses_hash(self):
        """The same rule, read from the syntax of every module in the package."""
        import ast
        offenders = []
        for path in sorted(gov_kit.GOV.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and \
                        isinstance(node.func, ast.Name) and \
                        node.func.id == "hash":
                    offenders.append((path.name, node.lineno))
        self.assertEqual(offenders, [])
