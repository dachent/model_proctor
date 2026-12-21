#!/usr/bin/env python3
"""The advancement gate takes its loop root and loopctl path from paths.py.

The hook's two roots were literals (C:/Dev/bootstrap-state/... and
C:/Tools/model-proctor/...) before STO-1. This drives the shipped hook with
MODEL_PROCTOR_LOOP_ROOT unset and the root supplied only through the paths
module's environment (BVH_PATH_LOOP_STATE), so a fallback to the old literal
cannot pass.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATHS_PY = ROOT / "core" / "paths.py"
HOOK = ROOT / "harnesses" / "kimi-code" / "hooks" / "proctor_advancement_gate.ps1"
PWSH = shutil.which("pwsh")


def _fake_loopctl(dir_, allowed):
    path = Path(dir_) / ("loopctl_allow.py" if allowed else "loopctl_block.py")
    payload = {"allowed": True, "reason": ""} if allowed else {
        "allowed": False, "reason": "test_stop"}
    path.write_text(
        "import json, sys\n"
        f"print(json.dumps({payload!r}))\n"
        "sys.exit(0)\n", encoding="utf-8")
    return path


@unittest.skipUnless(PWSH, "pwsh is not installed")
class GatePathsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gate-paths-"))
        self.state_root = self.tmp / "loop"
        self.state_dir = self.state_root / "state-1"
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "installed.json").write_text(
            json.dumps({"session_id": "sess-1"}), encoding="utf-8")
        self._saved = {}
        for key in ("MODEL_PROCTOR_LOOP_ROOT", "MODEL_PROCTOR_LOOPCTL",
                    "MODEL_PROCTOR_PYTHON", "MODEL_PROCTOR_PATHS",
                    "KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                    "BVH_PATH_LOOP_STATE", "MODEL_PROCTOR_LOOPCTL"):
            self._saved[key] = os.environ.get(key)
        os.environ.pop("MODEL_PROCTOR_LOOP_ROOT", None)
        os.environ.pop("KIMI_HOOKS_OFF", None)
        os.environ.pop("MODEL_PROCTOR_ADVANCEMENT_GATE", None)
        os.environ["BVH_PATH_LOOP_STATE"] = str(self.state_root)
        os.environ["MODEL_PROCTOR_PATHS"] = str(PATHS_PY)
        os.environ["MODEL_PROCTOR_PYTHON"] = sys.executable

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, loopctl, session_id="sess-1"):
        env = dict(os.environ)
        env["MODEL_PROCTOR_LOOPCTL"] = str(loopctl)
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=json.dumps({"tool_name": "Agent", "session_id": session_id,
                              "tool_input": {}}),
            capture_output=True, text=True, timeout=120, env=env)

    def test_gate_blocks_through_the_paths_root(self):
        run = self._run(_fake_loopctl(self.tmp, allowed=False))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("test_stop", run.stderr)

    def test_clean_twin_allows(self):
        run = self._run(_fake_loopctl(self.tmp, allowed=True))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_unbound_session_is_inert(self):
        run = self._run(_fake_loopctl(self.tmp, allowed=False), session_id="other")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_unresolvable_paths_falls_back_to_the_default_root(self):
        """A broken paths.py must not turn the gate into a silent allow.

        The base fell back to its built-in loop root; the paths-based version
        has to keep that root (one literal) and still walk the bound-loop
        decision path, not exit 0 at the first failure. The hook is copied out
        of the repo so no candidate paths.py exists at all.
        """
        hook = self.tmp / "gate.ps1"
        shutil.copy2(HOOK, hook)
        env = dict(os.environ)
        env["MODEL_PROCTOR_PATHS"] = str(self.tmp / "missing-paths.py")
        env["MODEL_PROCTOR_LOOPCTL"] = str(_fake_loopctl(self.tmp, allowed=False))
        env.pop("MODEL_PROCTOR_LOOP_ROOT", None)
        run = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(hook)],
            input=json.dumps({"tool_name": "Agent", "session_id": "sess-1",
                              "tool_input": {}}),
            capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("built-in default", run.stderr, run.stderr)
        self.assertNotIn("allowing (no loop state was consulted)", run.stderr)

    def test_the_default_root_literal_appears_once(self):
        source = HOOK.read_text("utf-8")
        self.assertEqual(source.count("C:/Dev/bootstrap-state/model-proctor/loop"), 1, source)
        self.assertNotIn("C:/Tools/model-proctor", source)
        self.assertIn("paths.py", source)


if __name__ == "__main__":
    unittest.main()
