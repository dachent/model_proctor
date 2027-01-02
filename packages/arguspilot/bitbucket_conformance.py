#!/usr/bin/env python3
"""bitbucket_conformance — the shipped Bitbucket code host, read-only, on one repo.

`live_conformance.py` points the Jira adapter at one live site; this is its
Bitbucket counterpart (TRK-2#1's Bitbucket half had none). It builds the shipped
`bar/hosts.BitbucketHost` over the shipped `gov/http_transport.HTTPTransport` for
one repository the owner names, calls **every read the approval bar makes** on the
host once, and prints one JSON line per method — the method's name and whether it
answered or refused, never a body, an account name or a URL:

    python packages/arguspilot/bitbucket_conformance.py --live \\
        --repo <workspace>/<repository> --pr <number> \\
        --credential-profile <name> --profiles <commands.json> \\
        [--account <account-id>]

What each name is:

  * `--repo` the **test repository** the owner names, `workspace/repository`
    (payment slugs), never a secret;
  * `--pr` the pull request the reads are made against — its own view binds the
    base ref and the head/base commits every other read needs;
  * `--credential-profile` a profile the machine's `--profiles` file maps to one
    command; that command prints the token, which lives in this process's memory
    and a request's Authorization header only — never in this command's argv, the
    file, a log or a refusal;
  * `--account` the platform's own **account id** of the login the token acts as.
    The bar's `lookup_by_key` asks "is *our* approval there", and the host learns
    who "we" are from this name; without it that read is not made and the run is
    not green (the alternative, the platform's `/2.0/user`, is not this
    repository, and nothing outside the repository is contacted).

**Read-only, before the network.** The guard is the seam the host is given: any
method but GET is refused there, and so is any URL outside the named repository —
the prefix is compared on the **decoded** path, so an encoded `..`, a doubled
encoding, a `\\`, a userinfo or a port is refused too; a paged `next` link inside
the repository passes. A write mode is not built in this step.

Without `--live`, or with any required name missing, the command exits 2 and
makes no call. `tree_of` is refused by the host by design (Bitbucket's REST states
no tree); that refusal is reported as such and is green. Exit 0 only when every
method answered or refused by design, and at least one answered: a run that calls
nothing, or leaves a read unreadable, is not green.

Stdlib only, Python 3.10. No test here reaches a network.
"""
import argparse
import json
import os
import sys
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
for _path in (os.path.join(_REPO, "core"), _HERE, os.path.join(_HERE, "gov")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import live_conformance  # noqa: E402  (the profile reader and the exit codes)
from bar import approval  # noqa: E402
from bar import hosts  # noqa: E402
from bar import inventory  # noqa: E402

INTERFACE = "CodeHost"
EXIT_OK = live_conformance.EXIT_OK
EXIT_REFUSED = live_conformance.EXIT_REFUSED
#: The repository root this API states, and the host the bearer may go to.
ROOT_PATH = "/2.0/repositories"
API_HOSTS = hosts.BitbucketHost.HOSTS
#: Every read the approval bar makes on the code host, once each. Found from the
#: callers: `bar/evidence.py` (pr_state, runs_for_commit, read_run,
#: required_checks, read_settings, read_pr_comments, same_tree),
#: `bar/decision.py` (changed_paths, pr_text, commit_message),
#: `bar/inventory.py` (read_blob), `bar/approval.py` (lookup_by_key, pr_state),
#: `bar/suite.py` (tree_of) and `gov/bar_hook.py` (list_prs, merged_into,
#: approvals_at). `read_head`, `compare` and `list_merged_prs` are dispatch,
#: closing and receipts reads, not the bar's; they are not called here.
READ_METHODS = (
    "pr_state", "pr_text", "commit_message", "approvals_at", "list_prs",
    "merged_into", "read_pr_comments", "read_settings", "required_checks",
    "runs_for_commit", "read_run", "read_blob", "tree_of", "same_tree",
    "changed_paths", "lookup_by_key",
)


class Refused(RuntimeError):
    """A request this command will not make, before the network: with a code."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail))


class RepositoryGuard:
    """GET, of the named repository, and nothing else — the seam the host gets.

    `forwarded` counts the requests that reached the transport behind it, so a
    refused method's own count is visibly zero.
    """

    def __init__(self, seam, repository):
        if not callable(seam):
            raise SystemExit("the read guard stands on a callable seam")
        parts = str(repository or "").strip().split("/")
        if len(parts) != 2 or not all(parts) or any(
                one in (".", "..") or "\\" in one or "?" in one or "#" in one
                for one in parts):
            raise SystemExit(
                "refused: --repo is <workspace>/<repository>, not %r"
                % (repository,))
        self._seam = seam
        self.repository = "%s/%s" % (parts[0], parts[1])
        self.prefix = "%s/%s" % (ROOT_PATH, self.repository)
        self.forwarded = 0

    def __call__(self, method, url, headers, body=None):
        if str(method).upper() != "GET":
            raise Refused(
                "write_refused",
                "this command reads: %s is not a GET" % (method,))
        if not self.inside(url):
            raise Refused(
                "outside_repository",
                "only %s's own requests leave this command" % (self.repository,))
        self.forwarded += 1
        return self._seam(method, url, headers, body)

    def inside(self, url):
        """Is this URL the named repository's own, read as the platform will read it?"""
        parts = urllib.parse.urlsplit(str(url or ""))
        if parts.scheme != "https" or parts.hostname not in API_HOSTS:
            return False
        if parts.port not in (None, 443) or parts.username or parts.password:
            return False
        raw = parts.path or ""
        path = urllib.parse.unquote(raw)
        # a second encoding would decode to another path at the platform
        if "%" in path or "\\" in path:
            return False
        if any(one in (".", "..") for one in path.split("/")):
            return False
        return path == self.prefix or path.startswith(self.prefix + "/")


def build(argv, *, seam=None):
    """(host, guard): the shipped BitbucketHost, read-only, over one seam.

    `seam` is the `(method, url, headers, body) -> Reply` callable; None is the
    shipped `gov/http_transport.HTTPTransport`. The guard stands in front of
    either, so a write or a foreign address is refused before the network.
    """
    options = argv if isinstance(argv, dict) else vars(argv)
    if not options.get("live"):
        raise SystemExit(
            "no live call: name the owner's test repository with --live --repo "
            "<workspace>/<repository> --pr <number> --credential-profile <name> "
            "--profiles <file>")
    missing = [name for name in ("repo", "credential_profile", "profiles")
               if not str(options.get(name) or "").strip()]
    if missing:
        raise SystemExit(
            "refused: a live run needs %s (the repository the owner names, the "
            "pull request read, and the credential's profile)"
            % ", ".join("--" + one.replace("_", "-") for one in missing))
    number = options.get("pr")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise SystemExit("refused: --pr is the pull request's number, not %r"
                         % (number,))
    guard = RepositoryGuard(
        seam if seam is not None else _http_transport(), options["repo"])
    reader = live_conformance._reader(options["credential_profile"],
                                      live_conformance._profiles(
                                          options.get("profiles")))
    host = hosts.BitbucketHost(guard, guard.repository, credential=reader,
                               principal=str(options.get("account") or ""))
    return host, guard


def _http_transport():
    import http_transport
    return http_transport.HTTPTransport()


def run(host, number, repo, *, account="", methods=READ_METHODS, out=None):
    """Every read once, one line each — never a body, an account or a URL.

    A method's line is `answered` (a value, or the platform's own stated absence),
    `refused_by_design` (the host says by name it cannot answer, `tree_of`), or
    `refused` with its code. A read that could not be attempted — the PR view
    unreadable, no run at the head, no account for "ours" — is `not_called`.
    """
    if not methods:
        raise SystemExit("refused: no read method was named, so nothing was read")
    lines = [] if out is None else out

    def record(name, state, code=None, answer=None):
        row = {"method": name, "state": state}
        if code:
            row["code"] = code
        if answer:
            row["answer"] = answer
        lines.append(row)
        return row

    def attempt(name, call):
        try:
            value = call()
        except hosts.NotImplementedRefusal as exc:
            record(name, "refused_by_design", exc.code)
            return None
        except hosts.NotThere:
            record(name, "answered", answer="not_found")
            return None
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.KEY_LOOKUP_MISSING:
                record(name, "answered", answer="key_lookup_missing")
                return None
            record(name, "refused", exc.code)
            return None
        except hosts.RateLimited:
            record(name, "refused", "rate_limited")
            return None
        except Exception as exc:                   # noqa: BLE001 - named, no pass
            code = getattr(exc, "code", None) or getattr(
                exc, "call", None) or type(exc).__name__
            record(name, "refused", str(code))
            return None
        record(name, "answered")
        return value

    number = int(number)
    view = attempt("pr_state", lambda: host.pr_state(number))
    if view is None:
        for name in methods[1:]:
            record(name, "not_called", "pr_unreadable")
        return lines
    head, base = view.head_sha, view.base_sha
    attempt("pr_text", lambda: host.pr_text(number))
    attempt("commit_message", lambda: host.commit_message(head))
    attempt("approvals_at", lambda: host.approvals_at(number, head))
    attempt("list_prs", lambda: host.list_prs(view.base_ref))
    attempt("merged_into", lambda: host.merged_into(view.base_ref))
    attempt("read_pr_comments", lambda: host.read_pr_comments(number))
    attempt("read_settings", lambda: host.read_settings(view.base_ref))
    attempt("required_checks", lambda: host.required_checks(view.base_ref))
    runs = attempt("runs_for_commit", lambda: host.runs_for_commit(repo, head))
    if runs:
        attempt("read_run", lambda: host.read_run(runs[0].run_id))
    elif runs is None:
        record("read_run", "not_called", "runs_unreadable")
    else:
        record("read_run", "not_called", "run_missing")
    attempt("read_blob", lambda: host.read_blob(head, inventory.PATH))
    attempt("tree_of", lambda: host.tree_of(head))
    attempt("same_tree", lambda: host.same_tree(base, head))
    attempt("changed_paths", lambda: host.changed_paths(base, head))
    if str(account or "").strip():
        attempt("lookup_by_key",
                lambda: host.lookup_by_key(approval.key_for(number, head)))
    else:
        record("lookup_by_key", "not_called", "account_unknown")
    return lines


def green(lines):
    """Every read answered or refused by design, and at least one answered."""
    states = [row.get("state") for row in lines]
    return (bool(lines) and "answered" in states
            and all(state in ("answered", "refused_by_design")
                    for state in states))


def main(argv=None, *, seam=None):
    parser = argparse.ArgumentParser(
        prog="bitbucket_conformance",
        description="the shipped Bitbucket code host, read-only, on the one "
                    "repository the owner names")
    parser.add_argument("--live", action="store_true",
                        help="the owner's explicit permission: this repository "
                             "may be read")
    parser.add_argument("--repo", default="",
                        help="the test repository, <workspace>/<repository>")
    parser.add_argument("--pr", type=int, default=0,
                        help="the pull request the reads are made against")
    parser.add_argument("--account", default="",
                        help="the platform's account id of the login the token "
                             "acts as (the bar's lookup asks who 'we' are)")
    parser.add_argument("--credential-profile", dest="credential_profile",
                        default="")
    parser.add_argument("--profiles", default="",
                        help="a JSON file of name -> argv (commands, no values)")
    args = parser.parse_args(argv)
    try:
        host, _guard = build(vars(args), seam=seam)
    except SystemExit as exc:
        print(json.dumps({"state": "refused", "detail": str(exc)}))
        return EXIT_REFUSED
    try:
        lines = run(host, args.pr, args.repo, account=args.account)
    except SystemExit as exc:
        print(json.dumps({"state": "refused", "detail": str(exc)}))
        return EXIT_REFUSED
    for row in lines:
        print(json.dumps(row, sort_keys=True))
    return EXIT_OK if green(lines) else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
