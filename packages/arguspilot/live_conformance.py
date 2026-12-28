#!/usr/bin/env python3
"""live_conformance — the frozen TrackeAdapter suite against one live Jira site.

The suite is `core/contract_suite.py`; the adapter is the shipped
`jira_adapter.JiraTrackerAdapter` over the shipped `JiraHttpTransport` and
`gov/http_transport.py`. This command is the only shipped way to point them at a
platform, and it makes **no call at all** unless the owner names the test project:

    python packages/arguspilot/live_conformance.py --live \\
        --site https://<site>.atlassian.net --project <TESTKEY> \\
        --account <api-account-email> --credential-profile <name> \\
        --profiles <commands.json> [--blocks-link "Blocks/inward"] [-v]

What each name is:

  * `--site` a **name** (`https://<site>.atlassian.net`), never a secret;
  * `--project` the **throwaway test project** the suite's scenarios create,
    transition, page and read an issue in — the owner's explicit permission
    that a live write may be made;
  * `--account` the API account's e-mail (a name);
  * `--credential-profile` a profile the machine's `--profiles` file maps to one
    command; that command prints the API token, which lives in this process's
    memory and in a request's Authorization header only — never in this command's
    argv, the file, a log or a refusal;
  * `--profiles` a JSON object `{"<name>": ["<program>", "<arg>", ...]}`; the
    machine's own mapping, no value in it.

Without `--live`, or with any of the four names missing, the command exits 2
with what is missing: a run nobody asked for makes no call.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
for _path in (os.path.join(_REPO, "core"), _HERE, os.path.join(_HERE, "gov")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402

INTERFACE = "TrackerAdapter"
EXIT_OK = 0
EXIT_REFUSED = 2
DEFAULT_BLOCKS = {"name": "Blocks", "direction": "inward"}


def _profiles(path):
    """The machine's name-to-argv mapping, read from one JSON file."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            body = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        raise SystemExit("profiles: %s cannot be read (%s)"
                         % (path, type(exc).__name__))
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise SystemExit("profiles: %s must hold an object of name -> argv" % path)
    return body


def _reader(name, profiles):
    """The credential reader: the profile's command, through the adapters' own."""
    import adapters
    try:
        table = adapters._profiles(profiles)
    except adapters.AdapterRefused as exc:
        raise SystemExit("profiles: %s" % (exc.detail or exc.code,)) from None
    if name not in table:
        raise SystemExit(
            "credential-profile %r is not in the --profiles file (it holds %s)"
            % (name, sorted(table)))
    return adapters._Profile(name, table[name])


def build(argv, *, seam=None):
    """The live adapter (or one over an injected seam, for a test).

    `seam` is the `(method, url, headers, body) -> Reply` callable the transport
    stands on; None is the shipped `gov/http_transport.HTTPTransport`.
    """
    options = argv if isinstance(argv, dict) else vars(argv)
    if not options.get("live"):
        raise SystemExit(
            "no live call: name the owner's test project with --live --site "
            "https://<site>.atlassian.net --project <TESTKEY> --account "
            "<api-account-email> --credential-profile <name> --profiles <file>")
    missing = [name for name in ("site", "project", "account",
                                 "credential_profile")
               if not str(options.get(name) or "").strip()]
    if missing:
        raise SystemExit(
            "refused: a live run needs %s (the owner's explicit test project and "
            "the names it is reached by)" % ", ".join("--" + one.replace("_", "-")
                                                      for one in missing))
    reader = _reader(options["credential_profile"],
                     _profiles(options.get("profiles")))
    if seam is None:
        # the shipped path: the adapter builds its own HTTP v3 transport
        return jira_adapter.JiraTrackerAdapter(
            transport=None, site=options["site"], account=options["account"],
            credential=reader,
            blocks_link_config=options.get("blocks_link") or DEFAULT_BLOCKS,
            done_statuses=options.get("done_statuses") or ["DONE"]), \
            options["project"]
    transport = jira_adapter.JiraHttpTransport(
        seam, site=options["site"], account=options["account"],
        credential=reader)
    adapter = jira_adapter.JiraTrackerAdapter(
        transport=transport,
        blocks_link_config=options.get("blocks_link") or DEFAULT_BLOCKS,
        done_statuses=options.get("done_statuses") or ["DONE"])
    return adapter, options["project"]


def run(adapter, project, *, verbose=False):
    """The whole frozen suite once, as one unittest test; `(rc, body)`."""

    class Contract(unittest.TestCase):
        def test_the_live_adapter_passes_the_frozen_suite(self):
            self.assertTrue(str(project or "").strip(),
                            "a live run names its test project")
            contract_suite.check_interface(self, INTERFACE, impl=adapter,
                                           expect="implemented")

    suite = unittest.TestLoader().loadTestsFromTestCase(Contract)
    stream = sys.stderr if verbose else open(os.devnull, "w", encoding="utf-8")
    try:
        result = unittest.TextTestRunner(stream=stream, verbosity=2 if verbose else 1).run(suite)
    finally:
        if stream is not sys.stderr:
            stream.close()
    failures = [str(one[1]).splitlines()[0] for one in
                list(result.failures or ()) + list(result.errors or ())]
    body = {"interface": INTERFACE, "tests": result.testsRun,
            "failures": len(result.failures or ()),
            "errors": len(result.errors or ()), "skipped": len(result.skipped or ()),
            "failed": failures[:10]}
    return (EXIT_OK if result.wasSuccessful() else EXIT_REFUSED), body


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="live_conformance",
        description="the frozen TrackerAdapter suite against one live Jira site "
                    "(the owner's throwaway test project only)")
    parser.add_argument("--live", action="store_true",
                        help="the owner's explicit permission: a live write may "
                             "be made on --project")
    parser.add_argument("--site", default="")
    parser.add_argument("--project", default="")
    parser.add_argument("--account", default="")
    parser.add_argument("--credential-profile", dest="credential_profile",
                        default="")
    parser.add_argument("--profiles", default="",
                        help="a JSON file of name -> argv (commands, no values)")
    parser.add_argument("--blocks-link", dest="blocks_link", default="",
                        help='the project\'s dependency link, "<name>/<direction>"')
    parser.add_argument("--done-statuses", dest="done_statuses", default="",
                        help="comma-separated done statuses (the project's words)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.blocks_link and "/" in args.blocks_link:
        name, direction = args.blocks_link.split("/", 1)
        args.blocks_link = {"name": name, "direction": direction}
    if args.done_statuses:
        args.done_statuses = [one.strip() for one in
                              args.done_statuses.split(",") if one.strip()]
    try:
        adapter, project = build(vars(args))
    except SystemExit as exc:
        print(json.dumps({"state": "refused", "detail": str(exc)}))
        return EXIT_REFUSED
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": (exc.detail or "")[:400]}))
        return EXIT_REFUSED
    rc, body = run(adapter, project, verbose=args.verbose)
    print(json.dumps(body, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    sys.exit(main())
