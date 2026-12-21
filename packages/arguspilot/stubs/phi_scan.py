"""Stand-in outbound scanner for the ported copy. NOT a production scanner.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/stubs/phi_scan.py

Usage: phi_scan.py <file> [<file> ...]. Exit 0 = clean, 1 = blocked, 2 = cannot scan. It blocks an
SSN-shaped number other than the documented allowlisted example, which is all the lifted
selftests assume of the real scanner. The real implementation arrives with SoT I14 (Plan 5b);
until then a project that handles real data must not use this stub.
"""
import re
import sys

ALLOW = {"123-45-6789"}
SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")


def main(argv):
    if len(argv) < 2:
        return 2
    blocked = False
    for path in argv[1:]:
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            return 2
        blocked = blocked or any(m not in ALLOW for m in SSN.findall(text))
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
