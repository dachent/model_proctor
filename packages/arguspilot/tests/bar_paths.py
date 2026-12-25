"""The bar's package on `sys.path`, for the tests that live elsewhere."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BAR = REPO / "packages" / "arguspilot" / "bar"
PKG = REPO / "packages" / "arguspilot"
if str(BAR) not in sys.path:
    sys.path.insert(0, str(BAR))
if str(PKG) not in sys.path:
    sys.path.insert(0, str(PKG))


def bar_module(name):
    """One of the bar's modules, imported with its own directory on the path."""
    import importlib
    return importlib.import_module(name)
