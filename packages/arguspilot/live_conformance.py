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
import urllib.parse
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
BASE = "/rest/api/3"


class ProjectGuard:
    """Every write outside the owner's test project is refused at the seam.

    r23 (17): the frozen suite's keys are not the owner's project, so a live run
    must not be able to write `PROJ-1` (or any other key) on the owner's site. A
    write (POST/PUT/DELETE/PATCH) passes only when it is a create **in** the named
    project or touches an issue whose key carries the project's prefix; every
    other write is refused by name here, before the platform sees it. Reads pass.
    """

    def __init__(self, seam, project):
        if not callable(seam):
            raise SystemExit("the write guard stands on a callable seam")
        if not str(project or "").strip():
            raise SystemExit("the write guard needs the project it may write in")
        self._seam = seam
        self.project = str(project).strip().upper()

    def __call__(self, method, url, headers, body=None):
        if str(method).upper() in ("POST", "PUT", "DELETE", "PATCH"):
            if not self._inside(str(url), body, str(method)):
                raise ifc_guard(
                    "guard", ifc_request_invalid(),
                    "%s %s is outside the owner's test project %s: nothing is "
                    "written" % (method, url.split("?")[0], self.project))
        return self._seam(method, url, headers, body)

    #: The POSTs that **read**: the enhanced JQL search is POST-only (the
    #: OpenAPI's `searchAndReconsileIssuesUsingJqlPost`), and a read is not a
    #: write -- it is let through by name, r24 (6).
    READS_BY_POST = (BASE + "/search/jql",)

    def _inside(self, url, body, method=""):
        path = urllib.parse.urlsplit(url).path
        if str(method).upper() == "POST" and path in self.READS_BY_POST:
            return True
        if BASE + "/issue" in path and path.endswith("/issue"):
            try:
                payload = json.loads((body or b"{}").decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return False
            fields = (payload or {}).get("fields") or {}
            project = (fields.get("project") or {}).get("key")
            return str(project or "").upper() == self.project
        marker = BASE + "/issue/"
        if marker in path:
            key = path.split(marker, 1)[1].split("/", 1)[0]
            return key.upper().startswith(self.project + "-")
        return False


def ifc_guard(call, code, detail):
    """The guard's refusal, typed as the interface's own (the transport re-raises)."""
    return ifc.InterfaceRefused("TrackerAdapter", call, code, detail)


def ifc_request_invalid():
    return ifc.REQUEST_INVALID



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
        # the shipped path: the adapter builds its own HTTP v3 transport, and the
        # write guard stands on the seam in front of it
        import http_transport
        guarded = ProjectGuard(http_transport.HTTPTransport(), options["project"])
        transport = jira_adapter.JiraHttpTransport(
            guarded, site=options["site"], account=options["account"],
            credential=reader, project=options["project"],
            owner=str(options.get("owner") or ""),
            cloud_id=str(options.get("cloud_id") or ""))
        return jira_adapter.JiraTrackerAdapter(
            transport=transport,
            blocks_link_config=options.get("blocks_link") or DEFAULT_BLOCKS,
            done_statuses=options.get("done_statuses") or ["DONE"]), \
            options["project"]
    transport = jira_adapter.JiraHttpTransport(
        ProjectGuard(seam, options["project"]),
        site=options["site"], account=options["account"], credential=reader,
        project=options["project"], owner=str(options.get("owner") or ""),
        cloud_id=str(options.get("cloud_id") or ""))
    adapter = jira_adapter.JiraTrackerAdapter(
        transport=transport,
        blocks_link_config=options.get("blocks_link") or DEFAULT_BLOCKS,
        done_statuses=options.get("done_statuses") or ["DONE"])
    return adapter, options["project"]


def probe(adapter, ticket, transition_to=""):
    """One ticket the owner names: read, comment, find it again, read it back.

    r24 (12): a refusal-only run is no live proof. On **one** ticket the owner
    names this makes the smallest real round trip the ledger needs: read the
    ticket, write one comment under a fresh intent key, find that key again on
    the ticket's own comments (`lookup_on`, the path that does not wait for the
    search), and read the comment back. With `--transition-to <state>` a
    transition is written and its state read back. The project guard still
    stands on the seam, so nothing outside that ticket can be written.
    """
    import secrets
    source = "jira:conformance:%s" % secrets.token_hex(4)
    key = "bvh:conformance:%s" % secrets.token_hex(6)
    body = "a conformance note (%s)" % source
    ticket = str(ticket or "").strip()
    if not ticket:
        raise SystemExit("--ticket is the one ticket the probe may write on")
    out = {"ticket": ticket, "source": source, "key": key}
    view = adapter.read_ticket(ticket)
    out["read"] = {"state": view.state, "title": view.title}
    delivery = adapter.comment(ticket, body, key)
    out["comment"] = {"remote_id": delivery.remote_id, "read_back": delivery.read_back}
    found = adapter.lookup_on(ticket, key)
    out["found"] = {"key": found.key, "remote_id": found.remote_id,
                    "kind": found.kind}
    carries = [one for one in adapter.read_comments(ticket)
               if one.key == key]
    out["comments_with_key"] = len(carries)
    if transition_to:
        state = str(transition_to).strip()
        moved = adapter.transition(ticket, state, source, key + ":transition")
        out["transition"] = {"to": state, "read_back": moved.read_back,
                             "mismatch": getattr(moved, "mismatch", None)}
        out["read_after"] = adapter.read_ticket(ticket).state
    out["settings"] = [{"name": one.name, "state": one.state, "value": one.value}
                       for one in adapter.read_settings()]
    return out


def run(adapter, project, *, verbose=False):
    """The halves of the frozen suite a live run may make, once; `(rc, body)`.

    r23 (17), honestly: the write-bearing valid CALLS (`check_return_types`) and
    the five scenarios write an issue the suite seeds under **fixed** keys
    (`PROJ-…`); on the owner's site those are not the owner's project, and the
    seam guard refuses them by name. So the live run is the set of calls that do
    not write: every frozen method's presence, and every documented refusal
    (which refuses on its arguments before a write). What needs a seeded world --
    the success calls and the scenarios -- is run against E2E-A's double, which
    is where a whole platform exists.
    """

    class Contract(unittest.TestCase):
        def test_the_live_adapter_speaks_the_frozen_surface(self):
            self.assertTrue(str(project or "").strip(),
                            "a live run names its test project")
            contract_suite.check_method_set(self, INTERFACE, adapter)
            contract_suite.check_documented_refusals(self, INTERFACE, adapter,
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
    parser.add_argument("--owner", default="",
                        help="the owner's account (the one who alone may move a "
                             "ticket to a done status); settings reads it") 
    parser.add_argument("--cloud-id", dest="cloud_id", default="",
                        help="the site's cloud id, for the automation API; "
                             "without it the automations stay unknown")
    parser.add_argument("--ticket", default="",
                        help="the one ticket the live probe may write on "
                             "(read, comment, find again, read back)")
    parser.add_argument("--transition-to", dest="transition_to", default="",
                        help="also transition the probe's ticket to this state "
                             "and read it back")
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
    body = {"suite": None}
    if args.ticket:
        try:
            body["probe"] = probe(adapter, args.ticket,
                                  transition_to=args.transition_to)
        except ifc.InterfaceRefused as exc:
            print(json.dumps({"state": "refused", "code": exc.code,
                              "detail": (exc.detail or "")[:400]}, indent=2))
            return EXIT_REFUSED
    rc, body["suite"] = run(adapter, project, verbose=args.verbose)
    print(json.dumps(body, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    sys.exit(main())
