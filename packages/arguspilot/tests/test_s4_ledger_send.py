#!/usr/bin/env python3
"""LED-6 R20 (G-4): the note before the send is not the send.

The governor records a prompt before it sends it, so that a steer arriving mid-turn
finds it and a lost reply keeps its id. That note says **about to send**; a second
event — or its state — says **sent**, and only a sent prompt is one the lane was
given. A send that failed is not prompted: the next tick records the reason again
and sends the same order under the same id, which the host looks up by id and
never delivers twice.

This node runs the real `Governor.tick()`: the first start's prompt raises, the
host is restored, and the second tick must wake the same session with the same
order.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from gov_kit import GovCase  # noqa: E402


def world(case):
    class Harness(GovCase):
        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


class AFailedSendIsSentAgain(unittest.TestCase):
    """A lane whose first prompt failed still gets its order."""

    def test_a_refused_first_prompt_is_not_prompted_and_is_sent_again(self):
        import interfaces as ifc
        case = world(self)
        governor = case.governor()
        real = governor.host.prompt

        def fails(*args, **kwargs):
            raise ifc.InterfaceRefused("SessionHost", ifc.ADAPTER_UNKNOWN,
                                       "the host did not answer")

        governor.host.prompt = fails
        try:
            first = case.tick(governor)
        finally:
            governor.host.prompt = real
        started = (first.dispatch.get("started") or [])[0]
        sid = started["session_id"]
        import dispatch
        prompt_id = dispatch.first_prompt_id(sid)
        self.assertEqual(started["prompt"]["state"], "refused", started["prompt"])
        self.assertFalse(governor.host.fake.prompts_seen(prompt_id),
                         "the refused prompt reached the host")
        second = case.tick(governor)
        woken = [one for one in second.dispatch.get("woken") or ()
                 if one.get("session_id") == sid]
        self.assertTrue(woken, second.dispatch)
        self.assertEqual(woken[0].get("prompt_id"), prompt_id, woken[0])
        self.assertEqual(woken[0].get("state"), "woken", woken[0])
        self.assertTrue(governor.host.fake.prompts_seen(prompt_id),
                        "the lane never got its order")


if __name__ == "__main__":
    unittest.main()
