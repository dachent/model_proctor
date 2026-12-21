"""Shared helpers for the ported arguspilot tests."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
REPO_ROOT = PKG.parents[1]
SOURCE_SHA = "591a5e2873262a1f1e14dc4b31e4882d6aea9321"


def run_module(script, *args, timeout=600):
    """Run a ported module's shipped CLI in a subprocess, with every temp
    variable and the working directory pointed at a fresh scratch directory."""
    with tempfile.TemporaryDirectory(prefix="arguspilot-test-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        for k in ("ARGUS_SELFTEST", "ARGUS_SESSION_ID", "DELEGATE_CONFIG"):
            env.pop(k, None)
        return subprocess.run([sys.executable, str(PKG / script), *args],
                              cwd=scratch, env=env, capture_output=True,
                              text=True, timeout=timeout)


def import_package():
    """Put the package directory on sys.path once and return it."""
    if str(PKG) not in sys.path:
        sys.path.insert(0, str(PKG))
    return PKG
