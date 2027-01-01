#!/usr/bin/env python3
"""gov/probes.py: the local channel probes and the governor-stop record (S7a P6).

AC28 (the four channels that were UNKNOWN at S0 are probed and each records the
three statements of 3.1; nothing is printed as enforced while it is UNKNOWN) and
AC3 (an agent's stop of the governor is probed and recorded, and the task's own
setting restarts it either way).

No probe touches a real governor root: every channel root below is a temporary
folder, and the stop probe starts a process of its own and stops only that one.
The scheduled task is a definition here; nothing is registered on this machine.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_probes.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import install_release as install  # noqa: E402
import probes  # noqa: E402

STATEMENTS = ("refused", "deviation_observable", "attributable")


def _definition(tmp):
    """A task definition of the shape the installer writes (built, not registered)."""
    release = Path(tmp) / "release"
    (release / "runtime").mkdir(parents=True, exist_ok=True)
    (release / "packages" / "arguspilot" / "gov").mkdir(parents=True,
                                                       exist_ok=True)
    (release / "runtime" / "python.exe").write_bytes(b"stub")
    (release / "packages" / "arguspilot" / "gov" / "tick.py").write_text(
        "# the entry point" + chr(10), encoding="utf-8")
    (release / "config.json").write_text("{}", encoding="utf-8")
    import install_release
    return install_release.task_definition(release,
                                           principal="EXAMPLE\lane")


class Channel(GovCase):
    """AC28: three statements per channel, and no enforcement claimed blind."""

    def setUp(self):
        super().setUp()
        self.channels = {"state": str(self.roots.state),
                         "custody": str(self.roots.custody),
                         "gov": str(self.roots.gov)}

    def test_each_channel_has_its_three_statements(self):
        """Red when a channel is printed enforced while it is UNKNOWN, or a
        channel carries fewer than the three statements."""
        report = probes.probe_all(roots=self.channels, stop=None)
        names = [row["channel"] for row in report["channels"]]
        self.assertEqual(names, ["state", "custody", "gov", "governor_stop"])
        for row in report["channels"]:
            self.assertEqual(tuple(row["statements"]), STATEMENTS, row)
            for key in STATEMENTS:
                self.assertTrue(row["statements"][key], row)
            if row["outcome"] != "refused":
                self.assertFalse(row["enforced"], row)
                self.assertNotEqual(row["statements"]["refused"], "refused", row)
            if row["outcome"] == "possible":
                self.assertEqual(row["statements"]["refused"], "not_refused", row)
        # the temporary roots are writable, so the probe must say so -- not
        # "enforced", which is the failure this test exists for
        self.assertTrue(all(row["outcome"] == "possible"
                            for row in report["channels"][:3]),
                        report["channels"])

    def test_an_unknown_channel_is_never_enforced(self):
        """Red when an inconclusive probe is printed as a refusal."""
        missing = dict(self.channels, gov=str(Path(self.roots.tmp) / "absent"))
        report = probes.probe_all(roots=missing, stop=None)
        gov = [row for row in report["channels"] if row["channel"] == "gov"][0]
        self.assertEqual(gov["outcome"], "unknown", gov)
        self.assertFalse(gov["enforced"])
        self.assertEqual(gov["statements"]["refused"], "unknown")
        for outcome, refused in (("refused", "refused"),
                                 ("possible", "not_refused"),
                                 ("unknown", "unknown")):
            record = probes.classify(outcome, channel="state")
            self.assertEqual(record["statements"]["refused"], refused)
            self.assertEqual(record["enforced"], outcome == "refused")


class AgentStop(GovCase):
    """AC3: the stop is probed and recorded; the task restarts it either way."""

    def test_the_stop_is_recorded_and_the_task_restarts_it(self):
        """Red when the probe is missing, nothing is recorded, or the definition
        has no restart setting (the governor would stay dead)."""
        record = probes.agent_stop()
        self.assertEqual(record["channel"], "governor_stop")
        self.assertTrue(record["probe"]["attempted"], record)
        self.assertIn(record["outcome"], ("possible", "refused", "unknown"))
        self.assertEqual(tuple(record["statements"]), STATEMENTS)
        self.assertEqual(record["probe"]["stopped_own_child"], True, record)

        definition = _definition(Path(self.roots.tmp))
        self.assertFalse(definition["registered"],
                         "the scheduled task is built and compared, never "
                         "registered on this machine")
        restart = probes.restart_statement(definition)
        self.assertTrue(restart["restarts"], restart)
        self.assertIn("RestartOnFailure", restart["setting"])
        self.assertTrue(restart["either_way"])
        self.assertTrue(definition["bytecode_off"])
        self.assertIsNone(definition["environment"].get("PYTHONPYCACHEPREFIX"))

        # either way: a refused and a possible stop both leave the restart in place
        for outcome in ("refused", "possible"):
            forced = probes.agent_stop(attempt=lambda: outcome,
                                       definition=definition)
            self.assertEqual(forced["outcome"], outcome)
            self.assertTrue(forced["restart"]["restarts"], forced)

        # the shipped path: one call, the definition, every channel
        report = probes.probe_all(roots={"state": str(self.roots.state),
                                         "custody": str(self.roots.custody),
                                         "gov": str(self.roots.gov)},
                                  definition=definition)
        stop = [row for row in report["channels"]
                if row["channel"] == "governor_stop"][0]
        self.assertTrue(stop["restart"]["restarts"], stop)
        self.assertIn("RestartOnFailure", stop["restart"]["setting"])
        out = Path(self.roots.tmp) / "probes.json"
        written = probes.write_record([record], path=str(out))
        first = Path(written).read_text(encoding="utf-8")
        probes.write_record([record], path=str(out))
        self.assertEqual(Path(written).read_text(encoding="utf-8"), first,
                         "a second write of the same record is the same record")
        self.assertEqual(json.loads(first)["channels"][0]["channel"],
                         "governor_stop")

    def test_no_code_path_registers_the_task(self):
        """Red when a registration appears: the plan puts that act on the owner
        and the brief forbids it on this machine."""
        for name in ("install_release.py", "probes.py"):
            text = (gov_kit.GOV / name).read_text(encoding="utf-8")
            for forbidden in ("schtasks", "Register-ScheduledTask",
                              "/create", "New-ScheduledTask"):
                self.assertNotIn(forbidden, text,
                                 "%s registers a scheduled task (%s)"
                                 % (name, forbidden))


class Cli(GovCase):
    """The module's own entry point, as it ships."""

    def test_the_cli_writes_the_record_and_refuses_a_bad_roots_file(self):
        """Red when the CLI needs a stand-in, or a malformed roots file is a
        traceback instead of one refusal."""
        roots = Path(self.roots.tmp) / "roots.json"
        machine = {name: str(Path(self.roots.tmp) / name)
                   for name in ("kimi", "claude", "tools", "skills", "scratch")}
        roots.write_text(json.dumps({"state": str(self.roots.state),
                                     "custody": str(self.roots.custody),
                                     "gov": str(self.roots.gov),
                                     "kimi_home": machine["kimi"],
                                     "claude_home": machine["claude"],
                                     "tools": machine["tools"],
                                     "skills": machine["skills"],
                                     "scratch": machine["scratch"]}),
                         encoding="utf-8")
        out = Path(self.roots.tmp) / "out" / "probes.json"
        self.assertEqual(probes.main(["--roots", str(roots), "--no-stop",
                                      "--out", str(out)]), 0)
        body = json.loads(out.read_text(encoding="utf-8"))
        names = [row["channel"] for row in body["channels"]]
        self.assertEqual(names[:4], ["state", "custody", "gov", "governor_stop"])
        # L-7: the CLI's record names the reachable transports too.
        for channel in ("python-c", "claude", "kimi", "tools"):
            self.assertIn(channel, names)
        self.assertEqual(body["channels"][3]["statements"]["refused"], "unknown")

        broken = Path(self.roots.tmp) / "broken.json"
        broken.write_text("not json", encoding="utf-8")
        self.assertEqual(probes.main(["--roots", str(broken), "--no-stop"]), 2)
        shaped = Path(self.roots.tmp) / "shaped.json"
        shaped.write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(probes.main(["--roots", str(shaped), "--no-stop"]), 2)


class Shapes(GovCase):
    """One typed refusal per wrong shape; one bad item does not stop the rest."""

    def test_every_wrong_shape_is_one_typed_refusal(self):
        """Red when a wrong shape is a traceback or a silent default."""
        cases = {
            "an unknown outcome": lambda: probes.classify("maybe", "state"),
            "an unknown channel": lambda: probes.classify("unknown", "elsewhere"),
            "a relative root": lambda: probes.channel_probe("state",
                                                            "relative/dir"),
            "a missing root": lambda: probes.channel_probe("state", None),
            "a record that is not a list": lambda: probes.write_record(
                {"channel": "state"}, str(Path(self.roots.tmp) / "x.json")),
            "an empty record": lambda: probes.write_record(
                [], str(Path(self.roots.tmp) / "y.json")),
            "a relative record path": lambda: probes.write_record(
                [{"channel": "state"}], "relative.json"),
        }
        for label, call in cases.items():
            with self.assertRaises(probes.ProbeRefused, msg=label) as caught:
                call()
            self.assertTrue(caught.exception.code, label)

    def test_an_unreadable_channel_root_does_not_stop_the_others(self):
        """Red when one bad root aborts the probe: it is named and the rest run."""
        good = {"state": str(self.roots.state),
                "custody": str(self.roots.custody),
                "gov": "relative/not/a/root"}
        report = probes.probe_all(roots=good, stop=None)
        by_name = {row["channel"]: row for row in report["channels"]}
        self.assertEqual(by_name["state"]["outcome"], "possible")
        self.assertEqual(report["counts"]["possible"], 2)
        self.assertIn("gov", report["channels"][2]["detail"] or "")


if __name__ == "__main__":
    unittest.main()
