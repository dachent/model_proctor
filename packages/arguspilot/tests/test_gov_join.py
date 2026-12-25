#!/usr/bin/env python3
"""The join's repairs (S7b-1's J3/J4 and the review's K1-K5), red before.

Each class is one finding the lead's review of S7b-2 named; on the joined head
before the repair every test here fails, and the log beside the lane's report
shows it:

* K1 — a condition's page key carries the episode: the rule's key the last cold
  beat, the governor's own the condition's occurrence.
* K2 — a provider failure counts only since the lane's last well-ended turn,
  and a hold ends when a later turn ends well or new input arrives; the hold is
  named in the tick record.
* K3 — an unreadable slot is busy, and named in `provider_source`.
* K4 — a just-started session whose turn the host does not show is busy, so the
  cap cannot be passed in the tick after a start.
* K5 — the beat's tracker read is throttled from the store, not every tick.
* J4 — the config's optional keys and the code's readers are one list (ast).
* J3 — a heartbeat that cannot be written names itself and never fails a tick
  (in `test_gov_heartbeat.py`).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_join.py" -v
"""
import ast
import hashlib
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
_REPO = _HERE.parents[1]
_GOV = _HERE.parent / "gov"

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import deadman  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages  # noqa: E402
import reasons  # noqa: E402
import tick  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
LANE = "s7a/lane-a"


class Comment:
    def __init__(self, body, key, comment_id="c-1", at="2026-12-24T00:00:00"):
        self.comment_id = comment_id
        self.body = body
        self.key = key
        self.at = at


def beat_comment(epoch, comment_id="beat"):
    return Comment(deadman.heartbeat_body(epoch), "bvh:heartbeat:%.3f" % epoch,
                   comment_id=comment_id)


def rule():
    return deadman.rule_definition(heartbeat_ticket="PROJ-2",
                                   page_ticket=TICKET)


def _target(key, lane, ticket=TICKET):
    body = dict(gov_kit.TARGET)
    body.update(key=key, lane=lane, tracker_ticket=ticket, repo="example/" + key)
    return body


class K1RuleEpisode(GovCase):
    """K1: a beat that came back and stopped again is a new page."""

    def test_a_returning_stall_is_a_new_episode(self):
        sent = []

        def deliver(payload):
            sent.append(payload)
            return {"comment_id": "p-%d" % len(sent)}

        def read_back(comment_id):
            return {"id": comment_id}

        first_beat = 1_798_000_000.0
        comments = [beat_comment(first_beat)]
        first = deadman.run_rule(rule(), at=first_beat + 1000,
                                 comments=comments, deliver=deliver,
                                 read_back=read_back)
        self.assertEqual(first["decision"]["page"], deadman.PAGE_STALE)
        self.assertEqual(len(sent), 1)
        # the beat comes back and stops again: the tracker still holds page one
        second_beat = first_beat + 5000
        second = deadman.run_rule(
            rule(), at=second_beat + 1000,
            comments=comments + [beat_comment(second_beat, "beat-2")],
            deliver=deliver, read_back=read_back,
            known=lambda key: ({"remote_id": "p-1"} if key == first["page"]["key"] else None))
        self.assertEqual(len(sent), 2,
                         "a returned stall sent no second page: %s"
                         % (second.get("page"),))
        self.assertNotEqual(second["page"]["key"], first["page"]["key"],
                            "the second episode kept the first episode's key")
        # and the same episode after the rule's state is lost is still one page
        cold = deadman.run_rule(
            rule(), at=second_beat + 1200,
            comments=comments + [beat_comment(second_beat, "beat-2")],
            deliver=deliver, read_back=read_back,
            known=lambda key: ({"remote_id": "p-2"} if key == second["page"]["key"] else None))
        self.assertIn("skipped", cold["page"])
        self.assertEqual(len(sent), 2)


class K1Occurrence(GovCase):
    """K1: a condition that closes and comes back is a new page."""

    def test_the_second_occurrence_has_its_own_key(self):
        governor = self.governor()
        store = governor.store()
        digest = "a" * 64
        first = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        self.assertEqual(first["occurrence"], 1)
        pages.clear_conditions(store, self.conn, set(),
                               at=governor.now())
        again = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        self.assertEqual(again["occurrence"], 2)
        self.assertNotEqual(again["key"], first["key"],
                            "the returning condition kept the first key")

    def test_a_returning_condition_posts_a_second_page(self):
        governor = self.governor()
        store = governor.store()
        tracker = governor.tracker
        writer = governor.writer()
        digest = "b" * 64
        text = "a condition that clears and comes back"
        first = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        one = pages.page(store, self.conn, writer, tracker, ticket=TICKET,
                         key=first["key"], code="probe", text=text,
                         at=governor.now(), state_root=self.roots.state)
        self.assertEqual(one.state, "delivered")
        pages.clear_conditions(store, self.conn, set(),
                               at=governor.now())
        again = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        two = pages.page(store, self.conn, writer, tracker, ticket=TICKET,
                         key=again["key"], code="probe", text=text,
                         at=governor.now(), state_root=self.roots.state)
        self.assertEqual(two.state, "delivered")
        pages_sent = [one for one in
                      governor._raw_tracker.comments.get(TICKET, ())
                      if "bvh:page:probe" in str(one.body)]
        self.assertEqual(len(pages_sent), 2,
                         "the returning condition sent %d page(s)"
                         % len(pages_sent))


class K2Provider(GovCase):
    """K2: attempts since the last well-ended turn; a hold has an end."""

    def _fail(self, governor, sid, status=429):
        governor.host.fake.finish(
            sid, "completed",
            error={"status_code": status, "message": "the provider said no",
                   "code": "rate_limited" if status == 429 else "unauthorized"})

    def test_one_old_failure_does_not_make_today_s_first_a_second(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 429)
        first = self.tick(governor)            # the one retry of that turn
        self.assertTrue([one for one in first.dispatch["woken"]
                         if one.get("reason") == "provider_error"], first.dispatch)
        governor.host.fake.finish(sid, "completed")     # a later turn ends well
        self.tick(governor)                      # it wakes the lane again
        self._fail(governor, sid, 429)          # today's first 429
        report = self.tick(governor)
        held = [one for one in report.dispatch["no_start"]
                if one.get("state") == "held"]
        self.assertFalse(held, "an old 429 made the new one a second attempt: %s"
                         % (held,))
        self.assertTrue([one for one in report.dispatch["woken"]
                         if one.get("reason") == "provider_error"],
                        report.dispatch)

    def test_a_hold_ends_when_a_later_turn_ends_well(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        report = self.tick(governor)
        self.assertTrue([one for one in report.dispatch["no_start"]
                         if one.get("state") == "held"], report.dispatch)
        # the owner talks to the session itself and that turn ends well
        one = governor.host.fake.sessions[sid]
        governor.host.fake._prompt(one, "owner-says-go",
                                   {"content": [{"type": "text", "text": "go"}]})
        governor.host.fake.finish(sid, "completed")
        report = self.tick(governor)
        self.assertFalse([row for row in report.dispatch["no_start"]
                          if row.get("state") == "held"],
                         "the hold outlived a later well-ended turn: %s"
                         % (report.dispatch,))
        self.assertFalse(reasons.held(self.conn, LANE),
                         "the hold row was not released: %r"
                         % (reasons.held(self.conn, LANE),))
        self.assertTrue([one for one in report.dispatch["woken"]],
                        "a released lane was not woken")

    def test_an_owner_directive_ends_a_hold(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        self.tick(governor)
        stamp = governor.now()
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES('r-1', 'directive', "
            "'go', ?, 'src-1', 'owner', 1, ?)",
            (hashlib.sha256(b"go").hexdigest(), stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at) VALUES('d-1', 'r-1', ?, 'go', ?)", (TICKET, stamp))
        self.conn.commit()
        report = self.tick(governor)
        self.assertFalse([row for row in report.dispatch["no_start"]
                          if row.get("state") == "held"],
                         "the hold outlived the owner's new directive")
        self.assertFalse(reasons.held(self.conn, LANE),
                         "the hold row was not released: %r"
                         % (reasons.held(self.conn, LANE),))
        self.assertTrue([one for one in report.dispatch["woken"]
                         if one.get("reason") == "new_input"], report.dispatch)

    def test_the_hold_is_named_in_the_tick_record(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        report = self.tick(governor)
        record = json.loads(gov_kit.events(self.conn, "tick")[-1]["payload"])
        self.assertTrue(record.get("held"), record)
        self.assertIn("401", json.dumps(record.get("held")))


class K1BarEpisode(GovCase):
    """K1 also covers S5's hook: its pages go through the governor's path."""

    def _hook(self, host, page, keys, governor):
        import bar_hook
        return bar_hook.Hook(
            host=host, account="gov-bot", refs=["integration/s2"],
            expected={"integration/s2": {"required_approvals": "present"}},
            page=page, posted=lambda key: key in keys,
            conn=self.conn, ledger=governor.store(),
            state_path=str(Path(self.roots.state) / "bar-drift.json"))

    def test_a_settings_drift_cured_and_returned_pages_again(self):
        from test_gov_bar_real import FakeHost
        host = FakeHost(prs=[], settings={"integration/s2": [
            ifc.SettingView("required_approvals", "not_wanted", "not set")]})
        paged, keys = [], set()

        def page(reason, key):
            paged.append((reason.code, key))
            keys.add(key)
            return "sent"

        governor = self.governor()
        hook = self._hook(host, page, keys, governor)
        hook.tick(now=1000.0, webhook="forced")
        self.assertTrue(paged, "the drift sent no page")
        host.settings["integration/s2"] = [ifc.SettingView(
            "required_approvals", "present", "1")]
        hook.tick(now=1100.0, webhook="forced")     # cured
        host.settings["integration/s2"] = [ifc.SettingView(
            "required_approvals", "not_wanted", "not set")]
        hook.tick(now=1200.0, webhook="forced")     # back
        self.assertEqual(len(paged), 2,
                         "a returned drift sent no second page: %s" % (paged,))
        self.assertNotEqual(paged[0][1], paged[1][1],
                            "the second episode kept the first key")

    def test_a_failed_revoke_cured_and_returned_pages_again(self):
        from test_gov_bar_real import FakeHost
        host = FakeHost(prs=[])
        paged, keys = [], set()

        def page(reason, key):
            paged.append((reason.code, key))
            keys.add(key)
            return "sent"

        governor = self.governor()
        hook = self._hook(host, page, keys, governor)
        import refusal
        reason = refusal.make("revoke_failed", "7", "the host did not show it gone")
        hook._page(reason, "revoke_failed:7:head")
        hook._clear("revoke_failed", "7")
        hook._page(reason, "revoke_failed:7:head")
        self.assertEqual(len(paged), 2,
                         "a returned revoke failure sent no second page: %s"
                         % (paged,))
        self.assertNotEqual(paged[0][1], paged[1][1])


class K3Unreadable(GovCase):
    """K3: an unreadable slot is busy, and named."""

    def test_an_unreadable_slot_is_busy_and_named(self):
        governor = self.governor()
        self.tick(governor)

        class Host:
            def session(self, session_id):
                raise RuntimeError("the host cannot be read")

        row = tick.reading_now(self.roots.state, governor.leases(), Host())
        self.assertGreaterEqual(row["provider_in_flight"], 1, row)
        self.assertIn("unreadable", row["provider_source"])


class K4CapAfterStart(GovCase):
    """K4: a start whose turn the host does not show yet is busy."""

    def test_the_cap_is_not_passed_in_the_tick_after_a_start(self):
        targets = [_target("t-%d" % n, "s7b/c%d" % n)
                   for n in (1, 2, 3)]
        targets.append(_target("t-4", "s7b/c4", "PROJ-2"))
        governor = self.governor(
            targets=targets,
            cap=dict(gov_kit.CAP, provider_max_in_flight=3))
        first = self.tick(governor)
        self.assertEqual(len(first.dispatch["started"]), 3, first.dispatch)
        # the host answers idle for them and shows no ended turn yet
        for one in governor.host.fake.sessions.values():
            one["activity"] = "idle"
            one["turn"] = None
            one["active"] = None
            one.pop("turns", None)
            one["turns"] = []
        row = tick.reading_now(self.roots.state, governor.leases(), governor.host)
        self.assertEqual(row["provider_in_flight"], 3,
                         "a just-started session whose turn is not shown was "
                         "not counted: %s" % (row,))
        report = self.tick(governor)
        self.assertEqual(len(report.dispatch["started"]), 0,
                         "the cap was passed in the tick after a start: %s"
                         % (report.dispatch,))


class K5Throttle(GovCase):
    """K5: the tracker is read only when a beat is due."""

    def test_a_beat_not_due_reads_no_comment(self):
        class Adapter:
            reads = 0

            def read_comments(self, ticket):
                self.reads += 1
                return []

            def comment(self, *args, **kwargs):
                raise AssertionError("a beat not due wrote a comment")

        adapter = Adapter()
        answer = deadman.write_tracker_heartbeat(
            adapter, "PROJ-2", epoch=1000.0, last_epoch=900.0)
        self.assertEqual(answer["state"], "not_due")
        self.assertEqual(adapter.reads, 0,
                         "the beat read the whole issue to learn it was fresh")


class J4ConfigReaders(unittest.TestCase):
    """J4: the optional keys and the code's readers are one list."""

    def _names(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found = set()

        def is_config(node):
            return ((isinstance(node, ast.Name) and node.id == "config")
                    or (isinstance(node, ast.Attribute)
                        and node.attr == "config"))

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if isinstance(function, ast.Attribute) and function.attr == "get" \
                    and is_config(function.value) and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value,
                                                                 str):
                    found.add(first.value)
            if isinstance(function, ast.Name) and function.id == "_path" \
                    and len(node.args) >= 2 \
                    and isinstance(node.args[0], ast.Name) \
                    and node.args[0].id == "config" \
                    and isinstance(node.args[1], ast.Constant) \
                    and isinstance(node.args[1].value, str):
                found.add(node.args[1].value)
            if isinstance(node, ast.Subscript) and is_config(node.value) \
                    and isinstance(node.slice, ast.Constant) \
                    and isinstance(node.slice.value, str):
                found.add(node.slice.value)
        return found

    def test_every_optional_key_has_a_reader_and_every_reader_a_key(self):
        known = set(tick.CONFIG_REQUIRED) | set(tick.CONFIG_OPTIONAL)
        readers = set()
        for name in ("tick.py", "adapters.py", "dispatch.py"):
            readers |= self._names(_GOV / name)
        self.assertFalse(readers - known,
                         "the code reads config keys the list does not name: %s"
                         % sorted(readers - known))
        self.assertFalse(set(tick.CONFIG_OPTIONAL) - readers,
                         "optional keys no shipped code reads: %s"
                         % sorted(set(tick.CONFIG_OPTIONAL) - readers))


if __name__ == "__main__":
    unittest.main()
