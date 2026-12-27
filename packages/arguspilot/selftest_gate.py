"""Shared process-local selftest token registry for the PROJ-758 spine.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/selftest_gate.py (verbatim; the port record is added only)

Every injection gate in the scaffold accepts a token minted here. Tokens are
generated fresh per Python process, so a caller who merely sets
``ARGUS_SELFTEST=1`` cannot unlock an injected callable, mint helper or
fixture build parameter. The environment value may be a single token or a
comma-separated list, which lets one harness enable several modules at once.

Honest residual (TRUST-BOUNDARY.md): a caller able to import this module in
the same process can read ``BASE`` and forge the marker. No cryptographic
boundary is claimed; the owner's merge is the external anchor.
"""
import os
import secrets

ENV = "ARGUS_SELFTEST"
TOKENS = set()


def mint():
    t = secrets.token_hex(16)
    TOKENS.add(t)
    return t


BASE = mint()


def active():
    raw = os.environ.get(ENV, "")
    return any(t and t in raw.split(",") for t in TOKENS)


def token():
    return BASE
