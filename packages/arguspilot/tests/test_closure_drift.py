#!/usr/bin/env python3
"""S6 P09: Done-category drift, reported in one tick (CLO-4, LED-1, 5 #30).

What is proved here, and by which test:

  * `Drift.test_a_done_given_outside_the_harness_shows_in_one_tick` — the ledger
    says CODING, the tracker says done: one `check` call reports it once, and a
    second call reports the same single fact (5 #30: one tick, not the next).
  * `Drift.test_a_done_category_transition_made_outside_the_harness_is_flagged`
    — the ledger holds DONE and the tracker sits in another done word: the move
    between done words was made outside the harness; the twin at the harness's
    own word is clean.
  * `Drift.test_a_reopened_ticket_is_not_fine` — the ledger holds DONE and the
    tracker is back in a workable word: the tick never calls that fine.
  * `Drift.test_a_ticket_that_cannot_be_read_is_named_and_does_not_stop_the_others`
    — an unreadable ticket is named, is neither fine nor drift, and the other
    ticket of the same tick is still judged.
  * `Drift.test_a_word_outside_the_project_s_lists_is_named_not_flagged` — a
    status in none of the three lists is named `unclassified` (CFG-1 R1).
  * `Drift.test_the_done_list_comes_from_the_project_config` — the words are the
    config's: the same tracker word is done under one config and workable under
    another, and the check's flag follows the config.
  * `Config.test_the_default_reader_is_the_project_config_module` — `done_words`
    with no reader imports `core/project_config.py`, calls `load` and
    `statuses`, and takes the lists from it (a stand-in module for S-PLN-B's,
    which is not in this base).
  * `Config.test_a_missing_config_module_is_refused_naming_it`,
    `Config.test_no_config_path_is_refused`,
    `Config.test_an_empty_done_list_is_refused` — missing = refused, and no
    built-in list stands behind it.
  * `Closed.test_a_route_that_starts_on_a_closed_ticket_fails` — a route on a
    closed ticket refuses `closed_ticket`, in the tracker and in the ledger
    alike, and the same tick reports it as `closed_route`; the twin routes.
  * `Closed.test_a_route_on_a_ticket_the_ledger_does_not_know_refuses`.
  * `Shapes.test_a_wrong_shaped_request_is_one_typed_refusal`.
  * `Shipped.test_the_check_runs_from_its_cli` — the shipped `--scene` command
    in a subprocess, relative paths, a real `control.db` and a real config file:
    the seed exits 1 with its code, the twin exits 0. This is also the registry
    seed's own run (CTL-1).

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_drift  # noqa: E402
import interfaces as ifc  # noqa: E402
import project_config  # noqa: E402
import state_schema as schema  # noqa: E402

DONE_WORDS = ["DONE", "Closed"]
WORKABLE_WORDS = ["To Do", "In Progress"]
HELD_WORDS = ["On Hold"]


def config_document(done=None, workable=None, held=None):
    """One complete CFG-1 config: a fixture target, invented, no real host.

    The same shape `core/tests/test_project_config.py::valid()` validates, so
    the real `project_config.validate` accepts it and the real `project_config.
    statuses` answers the lists this module reads (Q2: the stand-in is gone).
    """
    return {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "project": "PROJ",
                    "statuses": {"workable": list(workable or WORKABLE_WORDS),
                                 "done": list(done or DONE_WORDS),
                                 "held": list(held or HELD_WORDS)}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["PROJ-1", "PROJ-2"]},
        "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
        "verification": {"trusted_commands": [["make"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "settings": {"release_refs": ["refs/heads/release/*"]},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                        "publish": {"surfaces": ["plan"]}},
    }


class World:
    """One real control.db and one scene tracker."""

    def __init__(self, ledger=None, tracker=None, done=None, workable=None,
                 held=None):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p09-"))
        path = self.directory / "control.db"
        self.conn = schema.open_control(path, create=True)
        schema.set_incidents_source(self.conn, "control.db")
        for key, state in (ledger or {}).items():
            self.conn.execute(
                "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                "VALUES(?, ?, ?, 't', 't')", (key, key, state))
        self.conn.commit()
        self.config = self.directory / "project.json"
        self.config.write_text(json.dumps(config_document(done, workable, held)),
                               encoding="utf-8")
        self.tracker = closure_drift.SceneTracker(tracker or {})
        self.words = closure_drift.done_words(str(self.config))

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.directory, ignore_errors=True)

    def check(self, tickets=None, routes=()):
        return closure_drift.check(self.conn, self.tracker, self.words,
                                   tickets=tickets, routes=routes)


class Base(unittest.TestCase):
    def world(self, **kwargs):
        built = World(**kwargs)
        self.addCleanup(built.close)
        return built

    def kinds(self, report):
        return [one["kind"] for one in report.rows]


class Drift(Base):
    def test_a_done_given_outside_the_harness_shows_in_one_tick(self):
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "DONE"})
        report = world.check()
        self.assertEqual(self.kinds(report), ["done_not_recorded"])
        self.assertEqual(report.flags, ("done_not_recorded",))
        self.assertEqual(report.counts, {"found": 1, "read": 1, "failed": 0})
        # the same tick again is the same single fact, not a second one
        again = world.check()
        self.assertEqual(self.kinds(again), ["done_not_recorded"])

    def test_a_done_category_transition_made_outside_the_harness_is_flagged(self):
        world = self.world(ledger={"PROJ-7": "DONE"},
                           tracker={"PROJ-7": "Closed"})
        report = world.check()
        self.assertEqual(self.kinds(report), ["done_outside_harness"])
        self.assertIn("Closed", report.rows[0]["detail"])
        # the twin: the harness's own word, the ledger's own word
        twin = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"})
        clean = twin.check()
        self.assertEqual(clean.rows, ())
        self.assertTrue(clean.ok)
        self.assertEqual(clean.fine, ("PROJ-7",))

    def test_a_reopened_ticket_is_not_fine(self):
        world = self.world(ledger={"PROJ-7": "DONE"},
                           tracker={"PROJ-7": "In Progress"})
        report = world.check()
        self.assertEqual(self.kinds(report), ["closed_not_on_tracker"])
        self.assertEqual(report.flags, ("closed_not_on_tracker",))

    def test_a_ticket_that_cannot_be_read_is_named_and_does_not_stop_the_others(self):
        world = self.world(ledger={"PROJ-7": "CODING", "PROJ-8": "CODING"},
                           tracker={"PROJ-7": "unreadable", "PROJ-8": "DONE"})
        report = world.check()
        self.assertEqual(sorted(self.kinds(report)), ["done_not_recorded",
                                                      "unreadable"])
        self.assertIn("PROJ-7", [one["ticket"] for one in report.rows
                                 if one["kind"] == "unreadable"])
        self.assertIn("PROJ-8", [one["ticket"] for one in report.rows
                                 if one["kind"] == "done_not_recorded"])
        self.assertNotIn("PROJ-7", report.fine)
        self.assertEqual(report.counts, {"found": 2, "read": 1, "failed": 1})
        self.assertEqual(report.named, ("unreadable",))

    def test_a_word_outside_the_project_s_lists_is_named_not_flagged(self):
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "In Review"})
        report = world.check()
        self.assertEqual(self.kinds(report), ["unclassified"])
        self.assertEqual(report.flags, ())
        self.assertIn("PROJ-7", [one["ticket"] for one in report.rows])
        self.assertNotIn("PROJ-7", report.fine)

    def test_a_done_word_outside_the_config_is_named_and_counted_never_fine(self):
        # Q3: the harness writes DONE; a project whose done list is another word
        # (here only "Closed") does not contain it, so the ticket at DONE is
        # `unclassified` — named in the report and counted, never fine, and the
        # config's own word is what decides (P01 owns the mapping of the word)
        world = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"},
                           done=["Closed"])
        report = world.check()
        self.assertEqual(self.kinds(report), ["unclassified"])
        self.assertEqual(report.named, ("unclassified",))
        self.assertEqual(report.flags, ())
        self.assertEqual(report.fine, ())
        self.assertEqual(report.counts, {"found": 1, "read": 1, "failed": 0})
        self.assertEqual(report.rows[0]["word"], "DONE")
        # the config decides: the same tracker word, a done list that holds it,
        # and the ticket is fine — the word's mapping to a project's own
        # terminal word is P01's (Q3), and until it exists the project word
        # above is named rather than guessed at
        twin = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"},
                          done=["DONE"])
        clean = twin.check()
        self.assertEqual(clean.rows, ())
        self.assertEqual(clean.fine, ("PROJ-7",))

    def test_a_route_on_a_ledger_done_ticket_is_flagged_when_the_tracker_is_unreadable(self):
        """r31 (8): the ledger alone closes the ticket -- an unreadable tracker
        is no reason to leave a requested route unflagged."""
        world = self.world(ledger={"PROJ-7": "DONE"},
                           tracker={"PROJ-7": "unreadable"})
        report = world.check(routes=["PROJ-7"])
        self.assertIn("closed_route", self.kinds(report))
        self.assertEqual(report.flags, ("closed_route",))
        self.assertFalse(report.ok)

    def test_a_route_on_a_ledger_done_ticket_with_a_word_outside_the_lists_is_flagged(self):
        world = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "Done"})
        report = world.check(routes=["PROJ-7"])
        self.assertIn("closed_route", self.kinds(report))
        self.assertIn("unclassified", self.kinds(report))
        self.assertTrue(report.flags)

    def test_an_unreadable_ticket_is_not_ok(self):
        """r31 (8): named and left alone is not the same as ok."""
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "unreadable"})
        report = world.check()
        self.assertEqual(self.kinds(report), ["unreadable"])
        self.assertFalse(report.ok, "an unreadable ticket came out as ok")

    def test_a_route_on_a_word_in_none_of_the_lists_is_flagged(self):
        """r33 (2): a route on a tracker word in none of the project's lists
        cannot be judged -- flagged, and the report is not ok."""
        world = self.world(ledger={"PROJ-7": "CODING"}, tracker={"PROJ-7": "Done"})
        report = world.check(routes=["PROJ-7"])
        self.assertIn("route_unjudged", report.flags)
        self.assertIn("unclassified", self.kinds(report))
        self.assertFalse(report.ok)

    def test_a_route_key_with_a_trailing_space_is_normalised(self):
        """r33 (2): the key is stripped, so `"PROJ-7 "` is the ticket `PROJ-7`."""
        world = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"})
        report = world.check(routes=["PROJ-7 "])
        self.assertEqual(self.kinds(report), ["closed_route"])
        self.assertEqual(report.flags, ("closed_route",))

    def test_a_blank_route_key_is_refused(self):
        world = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"})
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            world.check(routes=["   "])
        self.assertIn(caught.exception.code,
                      (ifc.ARGUMENT_MISSING, closure_drift.TICKETS_INVALID))

    def test_a_route_on_a_held_ticket_is_flagged(self):
        """r35 (2): a route is runnable only from a workable tracker word."""
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "On Hold"})
        report = world.check(routes=["PROJ-7"])
        self.assertIn("route_refused", report.flags)
        self.assertFalse(report.ok)
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.route(world.conn, world.tracker, world.words, "PROJ-7")
        self.assertEqual(caught.exception.code, closure_drift.ROUTE_REFUSED)

    def test_a_route_on_a_missing_ledger_row_is_named_not_flagged(self):
        """S3-O44: no ledger row is a state no action starts from — and the
        module's own `no_ledger` row is the same fact, named.

        The route is refused (`ticket_unknown`); the report records it as
        `route_pending` and does not flag it, so the tick does not page a second
        time for a ticket the same report already names.
        """
        world = self.world(ledger={}, tracker={"PROJ-7": "In Progress"})
        report = world.check(routes=["PROJ-7"])
        self.assertEqual(report.flags, (), report.as_dict())
        self.assertIn(closure_drift.ROUTE_PENDING,
                      [one["kind"] for one in report.rows], report.as_dict())
        self.assertTrue(report.ok, report.as_dict())

    def test_a_route_from_a_state_with_no_action_is_flagged(self):
        """r35 (2): a state with no action is refused, and flagged.

        Every state the ledger's schema holds either has an action, is `DONE`,
        or is plan-stage; this checks the guard itself for a state a later
        schema may add, at the function `check` calls.
        """
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "In Progress"})
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift._route_from("PROJ-7", "In Progress", "SOMEDAY",
                                      world.words)
        self.assertEqual(caught.exception.code, closure_drift.ROUTE_REFUSED)

    def test_a_route_from_a_plan_stage_is_named_and_does_not_page(self):
        """S3-O44: a plan draft's missing action is the plan gate's condition.

        The route is still refused (the CLI's question has no answer), and the
        row is recorded, but it is **named**, never flagged: the plan gate's own
        refusal (`plan_publish_refused`, the council gate, the planner's pages)
        names what the plan is missing and pages it per ticket. Flagging here
        paged the owner a second time, the same sentence every tick, whenever a
        lane's target could not start while its plan was still being drafted.
        """
        for state in ("PLAN_DRAFT", "PLAN_PUBLISHED"):
            with self.subTest(ledger=state):
                world = self.world(ledger={"PROJ-7": state},
                                   tracker={"PROJ-7": "In Progress"})
                report = world.check(routes=["PROJ-7"])
                self.assertEqual(report.flags, (), report.as_dict())
                self.assertIn(closure_drift.ROUTE_PENDING,
                              [one["kind"] for one in report.rows],
                              report.as_dict())
                self.assertTrue(report.ok, report.as_dict())
                with self.assertRaises(closure_drift.DriftRefused) as caught:
                    closure_drift.route(world.conn, world.tracker, world.words,
                                        "PROJ-7")
                self.assertEqual(caught.exception.code,
                                 closure_drift.ROUTE_PENDING)

    def test_a_route_from_a_workable_ticket_still_routes(self):
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "In Progress"})
        report = world.check(routes=["PROJ-7"])
        self.assertEqual(report.flags, ())
        self.assertTrue(report.ok)
        self.assertEqual(
            closure_drift.route(world.conn, world.tracker, world.words, "PROJ-7"),
            {"ticket": "PROJ-7", "action": "code", "state": "CODING",
             "tracker": "In Progress"})

    def test_the_done_list_comes_from_the_project_config(self):
        # "Closed" is the project's done word here; the same tracker word is
        # workable under another config, and the flag follows the config
        first = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "Closed"})
        self.assertEqual(self.kinds(first.check()), ["done_not_recorded"])
        second = self.world(ledger={"PROJ-7": "CODING"},
                            tracker={"PROJ-7": "Closed"},
                            done=["DONE"],
                            workable=["Closed", "In Progress"])
        self.assertEqual(second.check().rows, ())
        self.assertTrue(second.check().ok)


class Config(unittest.TestCase):
    """Q2: the real CFG-1 module over a real config file — no stand-in."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p09-config-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.path = self.directory / "project.json"
        self.path.write_text(json.dumps(config_document()), encoding="utf-8")
        self.saved_modules = dict(sys.modules)
        self.addCleanup(self._restore)

    def _restore(self):
        if "project_config" in self.saved_modules:
            sys.modules["project_config"] = self.saved_modules["project_config"]
        else:
            sys.modules.pop("project_config", None)

    def test_the_default_reader_is_the_project_config_module(self):
        words = closure_drift.done_words(str(self.path))
        self.assertEqual(words.done, tuple(DONE_WORDS))
        self.assertEqual(words.workable, tuple(WORKABLE_WORDS))
        self.assertEqual(words.held, tuple(HELD_WORDS))
        self.assertEqual(words.path, str(self.path))
        # and it is the real module, not a stand-in: it is the one the runtime
        # imports, and its own validator ran (a config it rejects is refused)
        self.assertIs(closure_drift._project_config(), project_config)

    def test_the_real_validator_s_refusal_travels_as_a_config_refusal(self):
        # a config the real validator rejects (no held list) is refused here by
        # its own reason: my wrapper never invents a list for it
        document = config_document()
        del document["tracker"]["statuses"]["held"]
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words(str(self.path))
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_UNREADABLE)
        self.assertIn("schema_refused", caught.exception.detail)

    def test_a_missing_config_module_is_refused_naming_it(self):
        sys.modules["project_config"] = None      # an import of it now fails
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words(str(self.path))
        self.assertEqual(caught.exception.code,
                         closure_drift.CONFIG_UNREADABLE)
        self.assertIn("project_config", caught.exception.detail)
        del sys.modules["project_config"]

    def test_no_config_path_is_refused(self):
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words(None)
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_NOT_GIVEN)
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words("   ")
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_NOT_GIVEN)

    def test_an_empty_done_list_is_refused(self):
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words(str(self.path),
                                     read=lambda _path: (("To Do",), (), ()))
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_UNREADABLE)
        self.assertIn("no done status", caught.exception.detail)

    def test_a_reader_that_refuses_is_a_config_refusal(self):
        def refusing(_path):
            raise ifc.InterfaceRefused("ProjectConfig", "tracker.statuses.done",
                                       ifc.SCHEMA_REFUSED, "must not be empty")
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.done_words(str(self.path), read=refusing)
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_UNREADABLE)
        self.assertIn("schema_refused", caught.exception.detail)


class Closed(Base):
    def test_a_route_that_starts_on_a_closed_ticket_fails(self):
        for ledger, word in (("CODING", "DONE"), ("DONE", "DONE"),
                             ("DONE", "Closed")):
            world = self.world(ledger={"PROJ-7": ledger},
                               tracker={"PROJ-7": word})
            with self.assertRaises(closure_drift.DriftRefused) as caught:
                closure_drift.route(world.conn, world.tracker, world.words,
                                    "PROJ-7")
            self.assertEqual(caught.exception.code,
                             closure_drift.CLOSED_TICKET, (ledger, word))
        # the twin routes, and the same tick reports the closed one once
        twin = self.world(ledger={"PROJ-7": "CODING"},
                          tracker={"PROJ-7": "In Progress"})
        self.assertEqual(
            closure_drift.route(twin.conn, twin.tracker, twin.words, "PROJ-7"),
            {"ticket": "PROJ-7", "action": "code", "state": "CODING",
             "tracker": "In Progress"})
        report = twin.check(routes=["PROJ-7"])
        self.assertNotIn("closed_route", self.kinds(report))

    def test_a_closed_route_is_reported_in_the_same_tick(self):
        world = self.world(ledger={"PROJ-7": "DONE"}, tracker={"PROJ-7": "DONE"})
        report = world.check(tickets=["PROJ-7"], routes=["PROJ-7"])
        self.assertEqual(self.kinds(report), ["closed_route"])
        self.assertEqual(report.flags, ("closed_route",))

    def test_a_route_on_a_ticket_the_ledger_does_not_know_refuses(self):
        world = self.world(ledger={}, tracker={"PROJ-9": "In Progress"})
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.route(world.conn, world.tracker, world.words, "PROJ-9")
        self.assertEqual(caught.exception.code, closure_drift.TICKET_UNKNOWN)

    def test_a_route_on_a_ticket_with_no_ledger_row_is_named_not_paged(self):
        """S3-O44: the `no_ledger` row is the same fact, and it is named.

        The route is refused (`ticket_unknown`: nothing acts from nothing), and
        the row is recorded as `route_pending`; it is not a flag, because the
        module's own `no_ledger` row already says the tracker knows a ticket the
        ledger does not, and a page for it repeated the same sentence each tick a
        target could not start.
        """
        world = self.world(ledger={}, tracker={"PROJ-9": "In Progress"})
        report = world.check(routes=["PROJ-9"])
        self.assertEqual(report.flags, (), report.as_dict())
        self.assertIn("no_ledger", [one["kind"] for one in report.rows])
        self.assertIn(closure_drift.ROUTE_PENDING,
                      [one["kind"] for one in report.rows])
        self.assertTrue(report.ok, report.as_dict())

    def test_a_route_on_an_unclassified_word_refuses(self):
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "In Review"})
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.route(world.conn, world.tracker, world.words, "PROJ-7")
        self.assertEqual(caught.exception.code,
                         closure_drift.STATUS_UNCLASSIFIED)


def ledger_keys_of(world):
    return [row[0] for row in world.conn.execute(
        "SELECT key FROM tickets ORDER BY key")]


class Shapes(Base):
    def test_a_wrong_shaped_request_is_one_typed_refusal(self):
        world = self.world(ledger={"PROJ-7": "CODING"},
                           tracker={"PROJ-7": "DONE"})
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            world.check(tickets=7)
        self.assertEqual(caught.exception.code, closure_drift.TICKETS_INVALID)
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            world.check(tickets=["PROJ-7", 8])
        self.assertEqual(caught.exception.code, closure_drift.TICKETS_INVALID)
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.check(world.conn, world.tracker, "not words")
        self.assertEqual(caught.exception.code, closure_drift.CONFIG_NOT_GIVEN)
        with self.assertRaises(closure_drift.DriftRefused) as caught:
            closure_drift.route(world.conn, world.tracker, world.words, None)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Shipped(unittest.TestCase):
    """The CLI as it ships: a subprocess, relative paths, a real store."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p09-cli-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def run_scene(self, scene):
        (self.directory / "scene.json").write_text(json.dumps(scene),
                                                   encoding="utf-8")
        env = dict(__import__("os").environ, TEMP=str(self.directory),
                   TMP=str(self.directory), TMPDIR=str(self.directory),
                   PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(REPO / "packages" / "arguspilot"
                                 / "closure_drift.py"),
             "--scene", "scene.json"],
            cwd=str(self.directory), env=env, capture_output=True, text=True,
            timeout=120)

    def test_the_check_runs_from_its_cli(self):
        seed = {"case": "drift", "words": {"workable": WORKABLE_WORDS,
                                           "done": DONE_WORDS,
                                           "held": HELD_WORDS},
                "ledger": {"PROJ-7": "CODING"}, "tickets": {"PROJ-7": "DONE"},
                "routes": []}
        done = self.run_scene(seed)
        self.assertEqual(done.returncode, 1, done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "done_not_recorded")
        self.assertEqual(body["flags"], ["done_not_recorded"])
        self.assertEqual(body["done"], DONE_WORDS)
        twin = dict(seed, case="clean", ledger={"PROJ-7": "DONE"})
        clean = self.run_scene(twin)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertTrue(json.loads(clean.stdout)["ok"])

    def test_the_cli_flags_a_route_on_a_closed_ticket_it_cannot_read(self):
        """r31 (8) at the shipped entry point: ledger DONE, tracker unreadable,
        one route asked for -- a flag and exit 1, not ok."""
        scene = {"case": "unreadable-route",
                 "words": {"workable": WORKABLE_WORDS, "done": DONE_WORDS,
                           "held": HELD_WORDS},
                 "ledger": {"PROJ-7": "DONE"},
                 "tickets": {"PROJ-7": "unreadable"},
                 "routes": ["PROJ-7"]}
        drawn = self.run_scene(scene)
        self.assertEqual(drawn.returncode, 1, drawn.stderr)
        body = json.loads(drawn.stdout)
        self.assertEqual(body["code"], "closed_route")
        self.assertFalse(body["ok"])
        # the twin: the same unreadable ticket with no route is not ok either
        quiet = self.run_scene(dict(scene, case="unreadable", routes=[]))
        self.assertEqual(quiet.returncode, 1, quiet.stderr)
        self.assertFalse(json.loads(quiet.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
